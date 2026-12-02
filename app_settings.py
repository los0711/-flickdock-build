"""Persistent user preferences and a nonmodal settings panel for FlickDock.

Loading preferences never changes startup registration. A formal app reconciles
its own login item on startup and verifies explicit saves against the OS state.
"""
from __future__ import annotations

import json
import math
import os
import re
from collections import OrderedDict
from pathlib import Path
import sys
import threading
import weakref
from functools import wraps
from uuid import uuid4

from PySide6.QtCore import QByteArray, QCoreApplication, QElapsedTimer, QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QThread, QUrl, Signal
from PySide6.QtGui import QKeySequence, QColor, QFont, QFontDatabase, QPainter, QPainterPath, QPen, QGuiApplication, QIcon, QPixmap, QWheelEvent, QDesktopServices
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
                               QGraphicsDropShadowEffect, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QVBoxLayout, QGridLayout, QKeySequenceEdit, QScrollArea, QWidget, QSizePolicy,
                               QAbstractSpinBox, QPlainTextEdit, QSlider, QSpinBox, QColorDialog, QStyledItemDelegate, QLayout, QWidgetItem, QStackedLayout)
from PySide6.QtWidgets import QStyle, QStyleOptionButton, QStyleOptionViewItem, QProxyStyle, QListView, QListWidget
from PySide6.QtSvg import QSvgRenderer

from app_version import APP_VERSION
from platform_startup import (StartupManager, CallbackBackend,
                              startup_runtime_allowed as _platform_startup_allowed,
                              startup_command as _platform_startup_command,
                              read_startup_value as _platform_read_startup,
                              write_startup_value as _platform_write_startup)
from platform_native import remove_host_window_shadow
from surface_morph import paint_surface_shadow
from native_ui_common import SEGMENT_INSET_PX
from native_ui_common import (RADIUS_CONTROL_PX, RADIUS_PANEL_PX, reference_font, font_css_stack, rounded_popup, screen_for_widget, colors as ui_colors,
                              paint_rounded_surface, qss_color, RADIUS_CARD_PX, RADIUS_SUBCONTROL_PX, RADIUS_WINDOW_PX,
                              RoundedSurfaceFrame, RoundedScrollBar)


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "FlickDock"
SHELF_SHORTCUT = "Ctrl+Alt+Space"
OVERVIEW_SHORTCUT = "Ctrl+Alt+Shift+Space"
DOCK_EDGES = ("right", "left", "top", "bottom")
DOCK_RANGES = {"dock_position": (0, 100), "dock_length": (32, 600), "dock_thickness": (2, 40), "dock_opacity": (0, 100)}
CAPTURE_MODES = ("reference", "copy")
TRIGGER_VIEWS = ("compact", "expanded")
DEFAULT_SHAKE_SENSITIVITY = 50
SWITCH_TRANSITION_MS = 160
_NO_STARTUP_CHANGE = object()


def _startup_runtime_allowed():
    return _platform_startup_allowed()


def normalize_shortcut(value) -> str:
    if isinstance(value, QKeySequence):
        sequence = value
    elif isinstance(value, str):
        sequence = QKeySequence.fromString(value.strip(), QKeySequence.SequenceFormat.PortableText)
    else:
        raise ValueError("快捷键格式无效。")
    if sequence.isEmpty() or sequence.count() != 1:
        raise ValueError("请选择一个完整的组合快捷键。")
    key = sequence[0].key()
    if key in (Qt.Key.Key_unknown, Qt.Key.Key_Shift, Qt.Key.Key_Control,
               Qt.Key.Key_Alt, Qt.Key.Key_Meta, Qt.Key.Key_AltGr) or int(key) == 0:
        raise ValueError("快捷键需要包含一个普通按键，例如空格或字母。")
    normalized = sequence.toString(QKeySequence.SequenceFormat.PortableText)
    if not normalized:
        raise ValueError("请选择快捷键。")
    return normalized


def startup_command() -> str:
    return _platform_startup_command()


def _read_startup_value():
    return _platform_read_startup()


def _write_startup_value(value):
    _platform_write_startup(value)


_ORIGINAL_STARTUP_READ = _read_startup_value
_ORIGINAL_STARTUP_WRITE = _write_startup_value


def _startup_manager():
    # Existing isolated tests can still replace the legacy callbacks. Approval
    # callbacks in that adapter are no-ops, so those tests never reach the OS.
    backend = None
    if (_read_startup_value is not _ORIGINAL_STARTUP_READ
            or _write_startup_value is not _ORIGINAL_STARTUP_WRITE):
        backend = CallbackBackend(_read_startup_value, _write_startup_value)
    return StartupManager(backend=backend, runtime_allowed=_startup_runtime_allowed)


def _startup_registration(enabled):
    if not enabled:
        return None
    if sys.platform == "win32":
        import winreg
        return startup_command(), winreg.REG_SZ
    return startup_command(), 1


def _scroll_settings_instead(widget, event):
    ancestor = widget.parentWidget()
    while ancestor is not None:
        if isinstance(ancestor, QScrollArea):
            viewport = ancestor.viewport()
            forwarded = QWheelEvent(QPointF(viewport.mapFromGlobal(event.globalPosition().toPoint())),
                event.globalPosition(), event.pixelDelta(), event.angleDelta(), event.buttons(),
                event.modifiers(), event.phase(), event.inverted(), event.source(), event.pointingDevice())
            QCoreApplication.sendEvent(viewport, forwarded)
            event.accept()
            return
        ancestor = ancestor.parentWidget()
    event.ignore()


class SettingsOptionDelegate(QStyledItemDelegate):
    def __init__(self,view,combo):
        super().__init__(view);self._combo=weakref.ref(combo)

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        return QSize(size.width(), max(38, size.height() + 10))

    def paint(self,painter,option,index):
        combo=self._combo()
        c=ui_colors('dark' if combo is not None and combo.dark else 'light')
        copy=QStyleOptionViewItem(option)
        marker=getattr(self.parent(),'_dropdown_highlight',None)
        moving=marker is not None and marker.paint(painter,qss_color(c['hover']),RADIUS_SUBCONTROL_PX,option.rect)
        if option.state & (QStyle.State_Selected|QStyle.State_MouseOver):
            if not moving:paint_rounded_surface(painter,QRectF(option.rect).adjusted(0,1,0,-1),RADIUS_SUBCONTROL_PX,qss_color(c['hover']))
            copy.state &= ~(QStyle.State_Selected|QStyle.State_MouseOver)
        super().paint(painter,copy,index)


class _InlineComboStyle(QProxyStyle):
    def styleHint(self,hint,option=None,widget=None,returnData=None):
        if hint==QStyle.StyleHint.SH_ComboBox_Popup:return 0
        return super().styleHint(hint,option,widget,returnData)

class SettingsComboBox(QComboBox):
    """A readable theme-aware arrow while retaining native combo semantics."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.dark = False
        self.setProperty('settingsRoundedField',True)
        self.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setView(QListView(self))
        self.view().setVerticalScrollBar(RoundedScrollBar(Qt.Vertical,self.view(),
            thumb_color=lambda:ui_colors('dark' if self.dark else 'light')['input_border']))
        self.setMaxVisibleItems(8)
        self.setItemDelegate(SettingsOptionDelegate(self.view(),self))
        self._popup_style=_InlineComboStyle('Fusion');self._popup_style.setParent(self)
        self.setStyle(self._popup_style)
        from native_ui_common import PopupChevronMotion
        self._popup_chevron=PopupChevronMotion(self)
        from dropdown_motion import DropdownTextRoll
        self._text_roll=DropdownTextRoll(self,combo=True)
        rounded_popup(self.view().window())

    def wheelEvent(self, event):
        # Scrolling the settings page must never silently change a preference,
        # including when this control already has keyboard focus.
        _scroll_settings_instead(self, event)

    def showPopup(self):
        # Qt's private popup container has its own palette. Styling only the
        # item view leaves bright native strips above and below dark options.
        popup = self.view().window()
        self._popup_chevron.attach(popup)
        from native_ui_common import prepare_combo_popup,show_rounded_combo
        c=ui_colors('dark' if self.dark else 'light')
        prepare_combo_popup(popup,self.view(),c,margin=1)
        style=(f"QListView{{background:transparent;color:{c['text']};"
            "border:0;padding:5px;outline:0;}"
            "QListView::item{border:0;background:transparent;padding:5px 10px;margin:1px 0;}"
            f"QListView::item:selected{{background:transparent;color:{c['text']};}}"
            "QScrollBar:vertical{width:6px;background:transparent;}"
            "QScrollBar::handle:vertical{background:transparent;min-height:20px;}"
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
            "QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:transparent;}")
        if style!=self.view().styleSheet():self.view().setStyleSheet(style)
        show_rounded_combo(self,super().showPopup)

    def paintEvent(self, event):
        c=ui_colors('dark' if self.dark else 'light');p=QPainter(self)
        fill = c['control_hover'] if (self.underMouse() and self.isEnabled()) else c['input']
        paint_rounded_surface(p,self.rect(),RADIUS_CONTROL_PX,qss_color(fill),qss_color(c['ring'] if self.hasFocus() else c['input_border']))
        p.end()
        if self._text_roll.running:
            from PySide6.QtWidgets import QStyleOptionComboBox, QStylePainter
            style=QStyleOptionComboBox()
            self.initStyleOption(style);style.currentText=''
            painter=QStylePainter(self);painter.drawComplexControl(QStyle.CC_ComboBox,style)
            area=self.style().subControlRect(QStyle.CC_ComboBox,style,QStyle.SC_ComboBoxEditField,self)
            painter.setFont(self.font());painter.setPen(qss_color(c['text']))
            self._text_roll.paint(painter,QRectF(area),self.currentText());painter.end()
        else:super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor("#A1A5B2" if self.dark else "#5C5F6A"), 1.7)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        x, y = self.width() - 18, self.height() // 2
        p.translate(x,y);p.rotate(self._popup_chevron.angle);p.translate(-x,-y)
        p.drawLine(x - 4, y - 2, x, y + 2)
        p.drawLine(x, y + 2, x + 4, y - 2)


class SettingsSpinBox(QSpinBox):
    """Theme-aware step arrows without Qt's styled NoButtons text clipping."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.dark = False
        self.setProperty('settingsRoundedField',True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect,False)
        self.lineEdit().setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect,False)
        self.lineEdit().setTextMargins(8,0,0,0)
        self.lineEdit().installEventFilter(self)

    def setButtonSymbols(self,symbols):
        super().setButtonSymbols(symbols)
        self.lineEdit().setTextMargins(0 if symbols==QAbstractSpinBox.NoButtons else 8,0,0,0)

    def eventFilter(self,watched,event):
        if watched is self.lineEdit() and event.type()==QEvent.Type.Wheel:
            _scroll_settings_instead(self,event);return True
        return super().eventFilter(watched,event)

    def wheelEvent(self, event):
        _scroll_settings_instead(self, event)

    def paintEvent(self, event):
        if self.buttonSymbols() == QAbstractSpinBox.ButtonSymbols.NoButtons:
            # Keep Qt's styled NoButtons editor from collapsing to one pixel.
            self.lineEdit().setGeometry(8,3,max(1,self.width()-16),max(18,self.height()-6))
        c=ui_colors('dark' if self.dark else 'light');focused=QApplication.focusWidget()
        active=self.hasFocus() or focused is not None and self.isAncestorOf(focused)
        p=QPainter(self);paint_rounded_surface(p,self.rect(),8,qss_color(c['input']),qss_color(c['ring'] if active else c['input_border']));p.end()
        super().paintEvent(event)
        if self.buttonSymbols() == QAbstractSpinBox.ButtonSymbols.NoButtons:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor("#b9c6d9" if self.dark else "#66778e"), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        x = self.width() - 12
        upper, lower = self.height() // 4 + 1, 3 * self.height() // 4 - 1
        p.drawLine(x - 3, upper + 1, x, upper - 2)
        p.drawLine(x, upper - 2, x + 3, upper + 1)
        p.drawLine(x - 3, lower - 1, x, lower + 2)
        p.drawLine(x, lower + 2, x + 3, lower - 1)


class _SliderValueBubble(QWidget):
    """Small paint-only layer over the slider, inside its owning Qt window."""

    def __init__(self,slider):
        super().__init__(slider.window())
        self.slider=slider
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFixedSize(68,68)
        slider.destroyed.connect(self.deleteLater)
        self.hide()

    def paintEvent(self,event):
        slider=self.slider;spring=slider._bubble.values
        lift=max(0.,min(1.08,spring['y']))
        if lift<=.01:return
        palette=slider._slider_colors()
        painter=QPainter(self);painter.setRenderHint(QPainter.Antialiasing)
        center=QPointF(self.width()/2,self.height()-10)
        lag=slider._bubble_x.values['x']-slider._handle.values['x']
        shifted=center+QPointF(max(-12.,min(12.,lag)),-36*lift)
        font=reference_font();font.setPixelSize(10);painter.setFont(font)
        value=slider._value_text()
        radius=max(13.,min(27.,painter.fontMetrics().horizontalAdvance(value)/2+7))
        diameter=2*radius*(.5+.5*lift)
        bubble=QRectF(shifted.x()-diameter/2,shifted.y()-15*lift,diameter,30*lift)
        path=QPainterPath();path.addEllipse(bubble)
        # The neck narrows continuously as the raised badge separates.
        tether=max(0.,1.-lift/.93)*9.
        if tether>.12:
            bridge=QPainterPath();bridge.moveTo(center+QPointF(-7,1))
            bridge.cubicTo(center+QPointF(-tether,-7),shifted+QPointF(-tether,8),shifted+QPointF(-10,2))
            bridge.lineTo(shifted+QPointF(10,2))
            bridge.cubicTo(shifted+QPointF(tether,8),center+QPointF(tether,-7),center+QPointF(7,1))
            bridge.closeSubpath();path=path.united(bridge)
        painter.fillPath(path,qss_color(palette['action']))
        painter.setOpacity(max(0.,min(1.,(lift-.48)*2.4)))
        painter.setPen(qss_color(palette['on_action']))
        painter.drawText(bubble,Qt.AlignCenter,value)
        painter.end()


class SettingsSlider(QSlider):
    FOLLOW=(900,50)
    BUBBLE=(420,22)
    RELEASE=(300,14)
    GLIDE=(420,34)

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        # The 18px handle extends outside the 4px groove. macOS' compressed
        # native size hint must not become the widget's clipping rectangle.
        self.setMinimumHeight(28)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Fixed)
        self._pointer_offset=0.
        self._badge=None
        self._hovered=False
        self._key_badge=False
        from flickdock_motion import Spring
        self._handle=Spring(self,{'x':0.},self._handle_frame)
        self._bubble_x=Spring(self,{'x':0.},lambda _:self._bubble_frame())
        self._bubble=Spring(self,{'y':0.},lambda _:self._bubble_frame())
        self._press=Spring(self,{'w':1.},lambda _:self.update())
        self.valueChanged.connect(self._sync_handle)
        self.setCursor(Qt.PointingHandCursor)

    def _can_animate(self):
        from ui_transitions import motion_allowed
        return self.orientation()==Qt.Horizontal and self.isVisible() and self.isEnabled() and motion_allowed()

    def _slider_colors(self):
        return ui_colors(getattr(self.window(),'_applied_settings_theme','light'))

    def _value_text(self):
        value=self.sliderPosition()
        return self.valueCaption(value) if callable(getattr(self,'valueCaption',None)) else str(value)

    def _geometry(self):
        from PySide6.QtWidgets import QStyleOptionSlider
        option=QStyleOptionSlider();self.initStyleOption(option)
        groove=self.style().subControlRect(QStyle.CC_Slider,option,QStyle.SC_SliderGroove,self)
        handle=self.style().subControlRect(QStyle.CC_Slider,option,QStyle.SC_SliderHandle,self)
        return option,groove,handle

    def _sync_handle(self,*_,animate=False):
        if self.isSliderDown():return
        _,_,handle=self._geometry()
        x=QRectF(handle).center().x()
        if animate and self._can_animate():
            self._handle.animate_physical({'x':x},*self.GLIDE)
        else:
            self._handle.jump({'x':x});self._bubble_x.jump({'x':x})

    def _handle_frame(self,values):
        self.update()
        if self._badge is not None and self._badge.isVisible() and self._can_animate():
            self._bubble_x.animate_physical({'x':values['x']},260,18)
        self._bubble_frame()

    def _bubble_frame(self):
        if self._badge is None:return
        if self._bubble.values['y']<=.01 or not self.isVisible():
            self._badge.hide();return
        anchor=self.mapTo(self.window(),QPoint(round(self._handle.values['x']),self.height()//2))
        self._badge.move(anchor-QPoint(self._badge.width()//2,self._badge.height()-10))
        if not self._badge.isVisible():self._badge.show();self._badge.raise_()
        self._badge.update()

    def _feedback(self):
        if self.orientation()!=Qt.Horizontal:return
        raised=self.isSliderDown() or self._key_badge
        if raised and self._badge is None:self._badge=_SliderValueBubble(self)
        if self._can_animate():
            self._bubble.animate_physical({'y':float(raised)},*self.BUBBLE)
            self._press.animate_physical({'w':1.16 if self.isSliderDown() else 1.08 if self._hovered else 1.},520,16)
        else:
            self._bubble.jump({'y':float(raised)});self._press.jump({'w':1.})

    def _follow_pointer(self,point,groove,handle):
        x=point.x()-self._pointer_offset
        low=groove.left()+handle.width()/2
        high=groove.right()+1-handle.width()/2
        clamped=max(low,min(high,x))
        over=x-clamped
        target=clamped+math.copysign(18*(1-1/(abs(over)*.55/18+1)),over)
        if self._can_animate():self._handle.animate_physical({'x':target},*self.FOLLOW)
        else:self._handle.jump({'x':clamped});self._bubble_x.jump({'x':clamped})

    def _set_from_pointer(self,point):
        option,groove,handle=self._geometry()
        horizontal=self.orientation()==Qt.Horizontal
        span=max(1,(groove.width()-handle.width()) if horizontal else (groove.height()-handle.height()))
        position=((point.x()-groove.left()-handle.width()/2) if horizontal else
                  (point.y()-groove.top()-handle.height()/2))-self._pointer_offset
        value=QStyle.sliderValueFromPosition(self.minimum(),self.maximum(),max(0,min(span,round(position))),span,option.upsideDown)
        self.setSliderPosition(value)
        if horizontal:self._follow_pointer(point,groove,handle)

    def mousePressEvent(self,event):
        if event.button()!=Qt.LeftButton or not self.isEnabled():
            super().mousePressEvent(event);return
        _,_,handle=self._geometry()
        point=event.position();horizontal=self.orientation()==Qt.Horizontal
        self._pointer_offset=((point.x()-handle.center().x()) if horizontal else (point.y()-handle.center().y())) if handle.contains(point.toPoint()) else 0.
        self._key_badge=False
        self.setFocus(Qt.MouseFocusReason);self.setSliderDown(True);self._set_from_pointer(point);self._feedback();event.accept()

    def mouseMoveEvent(self,event):
        if self.isSliderDown():self._set_from_pointer(event.position());event.accept();return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self,event):
        if event.button()==Qt.LeftButton and self.isSliderDown():
            self._set_from_pointer(event.position());self.setSliderDown(False)
            if self._can_animate():
                _,_,handle=self._geometry()
                self._handle.animate_physical({'x':QRectF(handle).center().x()},*self.RELEASE)
            else:self._sync_handle()
            self._feedback();event.accept();return
        super().mouseReleaseEvent(event)

    def enterEvent(self,event):
        self._hovered=True;self._feedback()
        super().enterEvent(event)

    def leaveEvent(self,event):
        self._hovered=False;self._feedback()
        super().leaveEvent(event)

    def focusOutEvent(self,event):
        self._key_badge=False;self._feedback()
        super().focusOutEvent(event)

    def keyPressEvent(self,event):
        if event.key() not in (Qt.Key_Left,Qt.Key_Right,Qt.Key_Up,Qt.Key_Down,Qt.Key_PageUp,Qt.Key_PageDown,Qt.Key_Home,Qt.Key_End):
            super().keyPressEvent(event);return
        previous=self._handle.values['x']
        super().keyPressEvent(event)
        if self._can_animate():self._handle.jump({'x':previous})
        self._sync_handle(animate=True);self._key_badge=True;self._feedback()

    def resizeEvent(self,event):
        super().resizeEvent(event);self._sync_handle()

    def showEvent(self,event):
        super().showEvent(event);self._sync_handle()

    def hideEvent(self,event):
        self._key_badge=False;self._hovered=False;self.setSliderDown(False)
        self._bubble.jump({'y':0.});self._press.jump({'w':1.})
        self._sync_handle()
        if self._badge is not None:self._badge.hide()
        super().hideEvent(event)

    def wheelEvent(self, event):
        _scroll_settings_instead(self, event)

    def paintEvent(self,event):
        if self.orientation()!=Qt.Horizontal:
            super().paintEvent(event);return
        option,native_groove,native_handle=self._geometry()
        groove=QRectF(native_groove);handle=QRectF(native_handle)
        animate=self._handle._timer.isActive() or self.isSliderDown()
        if animate:
            stretch=1+min(.36,abs(self._handle._velocities['x'])/2400)
            press=self._press.values['w']
            handle.setSize(QSize(round(handle.width()*press*stretch),round(handle.height()*press/stretch)))
            handle.moveCenter(QPointF(self._handle.values['x'],groove.center().y()))
        c=self._slider_colors()
        p=QPainter(self);paint_rounded_surface(p,groove,groove.height()/2,qss_color(c['border']))
        center=max(groove.left(),min(groove.right(),handle.center().x()))
        start,end=(center,groove.right()) if option.upsideDown else (groove.left(),center)
        fill_color=qss_color(c['action'] if self.isEnabled() else c['muted'])
        fill=QRectF(start,groove.top(),max(0.,end-start),groove.height())
        if not fill.isEmpty():paint_rounded_surface(p,fill,groove.height()/2,fill_color)
        if self.height()-groove.center().y()>=12:
            for tick in range(11):
                x=groove.left()+native_handle.width()/2+(groove.width()-native_handle.width())*tick/10
                lit=x>=center if option.upsideDown else x<=center
                p.fillRect(QRectF(x-.5,groove.center().y()+9,1,3 if tick in (0,5,10) else 2),
                           qss_color(c['secondary'] if lit else c['border']))
        paint_rounded_surface(p,handle,min(handle.width(),handle.height())/2,fill_color,
                              qss_color(c['ring']) if self.hasFocus() else None)
        p.end()


class UpdateActivityBar(QWidget):
    """Inline transfer progress, or an honest indeterminate preparation pulse."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(4)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAccessibleName("更新进度")
        self.active = False
        self.fraction = None
        self.dark = False
        self._clock = QElapsedTimer()
        from display_frames import FramePulse
        self._timer = FramePulse(self,follow_refresh_rate=True)
        self._timer.timeout.connect(self.update)
        self.hide()

    def set_activity(self, state, received=0, total=0):
        previous_active = self.active
        self.active = state in ("checking", "downloading", "verifying", "installing", "cancelling")
        self.fraction = min(1., max(0., received / total)) if state == "downloading" and total > 0 else None
        self.setAccessibleDescription("正在安装更新" if state == "installing" else "正在处理更新")
        self.setFixedHeight(4 if self.active else 0)
        self.setVisible(self.active)
        if self.active and self.fraction is None:
            if not previous_active or not self._clock.isValid(): self._clock.start()
            from native_ui_common import reduced_motion
            if self.isVisible() and not reduced_motion(): self._timer.start()
            else:self._timer.stop()
        else:
            self._timer.stop()
            if not self.active:self._clock.invalidate()
        self.update()
        if not self.active:
            # Invalidate the translucent parent's effect cache as well as the
            # hidden child, otherwise the last blue stripe can remain on Win.
            parent=self.parentWidget()
            if parent:
                parent.updateGeometry()
                if parent.layout():parent.layout().activate()
                effect=parent.graphicsEffect()
                if previous_active and effect and effect.isEnabled():
                    # Hiding the child may leave QGraphicsEffect's cached source
                    # intact on Windows. Explicitly retire that source once.
                    effect.setEnabled(False);effect.setEnabled(True)
                parent.update();parent.window().update()
                QTimer.singleShot(0,parent,parent.update)

    def showEvent(self, event):
        if self.active and self.fraction is None:
            if not self._clock.isValid(): self._clock.start()
            from native_ui_common import reduced_motion
            if not reduced_motion():self._timer.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        if not self.active:return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_rounded_surface(painter,self.rect(),2,QColor("#404040" if self.dark else "#e5e5e5"))
        ink=QColor(ui_colors('dark' if self.dark else 'light')['action'])
        if self.fraction is not None:
            paint_rounded_surface(painter,QRectF(0,0,self.width()*self.fraction,self.height()),2,ink)
        else:
            from native_ui_common import reduced_motion
            phase = .5 if reduced_motion() else (self._clock.elapsed() % 1400) / 1400 if self._clock.isValid() else 0
            if reduced_motion():self._timer.stop()
            width = self.width() * .25
            paint_rounded_surface(painter,QRectF((self.width()+width)*phase-width,0,width,self.height()),2,ink)


class SettingsCheckBox(QCheckBox):
    """Keep a vector check visible over the styled indicator at every DPI."""
    def indicator_rect(self):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        return self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, self)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            painter = QPainter(self)
            if not self.isEnabled(): painter.setOpacity(.65)
            tint=ui_colors('dark' if getattr(self,'dark',False) else 'light')['on_action']
            svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="m5 12 5 5L19 7" fill="none" stroke="{tint}" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
            QSvgRenderer(QByteArray(svg.encode('utf8'))).render(painter, QRectF(self.indicator_rect()))


class SettingsToggleSwitch(SettingsCheckBox):
    """Compact switch whose painted track is the only pointer target."""
    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.dark = False
        self.setObjectName("settingsToggle")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(38)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        from display_frames import DisplayAnimation
        from ui_transitions import exit_curve
        self._thumb_position=1. if self.isChecked() else 0.
        self._thumb_motion=DisplayAnimation(self);self._thumb_motion.setDuration(SWITCH_TRANSITION_MS)
        self._thumb_motion.setEasingCurve(exit_curve());self._thumb_motion.valueChanged.connect(self._move_thumb)
        # QCheckBox user clicks advance via nextCheckState(), which does not
        # call the Python checkStateSet override on every Qt backend.
        self.toggled.connect(self._transition_thumb)

    def checkStateSet(self):
        super().checkStateSet()
        if hasattr(self,'_thumb_motion') and self.signalsBlocked():
            self._thumb_motion.stop();self._move_thumb(1. if self.isChecked() else 0.)

    def _transition_thumb(self, checked):
        from native_ui_common import reduced_motion
        target=1. if checked else 0.
        self._thumb_motion.stop()
        if not self.isVisible() or self.signalsBlocked() or reduced_motion():
            self._move_thumb(target);return
        self._thumb_motion.setStartValue(self._thumb_position);self._thumb_motion.setEndValue(target)
        self._thumb_motion.start()

    def _move_thumb(self,value):
        self._thumb_position=max(0.,min(1.,float(value)));self.update()

    def hideEvent(self,event):
        self._thumb_motion.stop();self._move_thumb(1. if self.isChecked() else 0.)
        super().hideEvent(event)

    def sizeHint(self):
        base = super().sizeHint()
        return QSize(max(190, base.width() + 38), max(38, base.height()))

    def hitButton(self, position):
        return QRectF(self.width()-44,(self.height()-22)/2,38,22).contains(position)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            painter.setOpacity(.46)
        c=ui_colors('dark' if self.dark else 'light')
        painter.setPen(QColor(c['text']))
        painter.setFont(self.font())
        painter.drawText(QRectF(0, 0, max(0, self.width()-54), self.height()),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         self.text())
        # Keep the switch and its keyboard outline inside the widget's paint
        # bounds so neither edge disappears at fractional display scale.
        track = QRectF(self.width()-44, (self.height()-22)/2, 38, 22)
        painter.setPen(Qt.PenStyle.NoPen)
        off=QColor('#363942' if self.dark else '#D0D3DC');on=QColor(c['brand_accent']);position=self._thumb_position
        track_color=QColor(*(round(a+(b-a)*position) for a,b in zip(off.getRgb(),on.getRgb())))
        if self.underMouse() and self.isEnabled():track_color=track_color.lighter(108 if self.dark else 95)
        paint_rounded_surface(painter,track,11,track_color)
        knob_x = track.left()+2+16*position
        off_thumb,on_thumb=QColor('#FAFAFC'),QColor(c['brand_accent_ink'])
        painter.setBrush(QColor(*(round(a+(b-a)*position) for a,b in zip(off_thumb.getRgb(),on_thumb.getRgb()))))
        inset=.5 if self.isDown() else 0.
        painter.drawEllipse(QRectF(knob_x,track.top()+2,18,18).adjusted(inset,inset,-inset,-inset))
        from native_ui_common import keyboard_focus_visible
        if keyboard_focus_visible(self):
            paint_rounded_surface(painter,track.adjusted(-2,-2,2,2),13,QColor(Qt.transparent),QColor(c['ring']))


def _settings_button_surface(button,painter):
    theme=('dark' if button.dark else 'light') if hasattr(button,'dark') else getattr(button.window(),'_applied_settings_theme',getattr(button.window(),'_theme','light'))
    c=ui_colors(theme);name=button.objectName();enabled=button.isEnabled();down=enabled and button.isDown();hover=enabled and button.underMouse()
    edge=None;radius=8
    if button.property('trafficColor'):
        fill=button.property('trafficColor');radius=min(button.width(),button.height())/2
    elif name in ('settingsLink','settingsAuthor','settingsClose','authorClose','accountModalClose'):
        fill=c['control_pressed'] if down else c['control_hover'] if hover else 'transparent'
    elif name=='settingsSave':fill=c['control'] if not enabled else c['action_pressed'] if down else c['action_hover'] if hover else c['action']
    elif name=='settingsUpdate' and button.property('updateAvailable'):
        fill=('#43DC6A' if theme=='dark' else '#12733C') if hover or down else ('#30D158' if theme=='dark' else '#168545')
    elif name=='settingsColorButton':
        fill=c['selected'] if down else c['hover'] if hover else c['input'];edge=c['input_border']
    else:
        base=c['surface'] if button.window().objectName() in ('flickdockAuthor','flickdockLicenses') else c['control']
        fill=c['selected'] if down else c['hover'] if hover else base
    if enabled and button.property('keyboardFocus'):edge=c['ring']
    paint_rounded_surface(painter,button.rect(),radius,qss_color(fill),None if edge is None else qss_color(edge))


class _SettingsButton(QPushButton):
    def paintEvent(self,event):
        from PySide6.QtWidgets import QStylePainter
        from native_ui_common import button_style_option
        p=QStylePainter(self);_settings_button_surface(self,p)
        option=button_style_option(self);option.rect=self.style().subElementRect(QStyle.SE_PushButtonContents,option,self)
        p.drawControl(QStyle.CE_PushButtonLabel,option);p.end()


class SettingsResetButton(QPushButton):
    """Paint the reset SVG in logical coordinates instead of scaling a bitmap."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.dark = False
        self.setObjectName("settingsReset")
        self.setProperty('flickdockIconOnly',True)
        self.setFixedSize(36, 34)
        self.setAccessibleName("恢复默认摇动灵敏度 50")
        self.setToolTip("恢复默认值 50")

    def paintEvent(self, event):
        style_painter=QPainter(self);_settings_button_surface(self,style_painter);style_painter.end()
        ink = "#b2b2b2" if self.dark else "#686868"
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M4 10a8 8 0 1 1 1 7M4 4v6h6" fill="none" stroke="{ink}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
        painter = QPainter(self)
        QSvgRenderer(QByteArray(svg.encode("utf8"))).render(painter, QRectF((self.width()-17)/2, (self.height()-17)/2, 17, 17))


class SettingsCloseButton(QPushButton):
    """A full-size close target with an exactly centered vector cross."""
    def __init__(self, parent=None, *, glyph_size=18):
        super().__init__(parent)
        self.dark = False
        self.glyph_size = glyph_size
        self.setObjectName("settingsClose")
        self.setProperty('flickdockIconOnly',True)
        self.setFixedSize(40, 40)
        self.setAccessibleName("关闭设置")
        self.setToolTip("关闭设置")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        self._keyboard_focus = False

    @property
    def glyph_rect(self):
        size = self.glyph_size
        return QRectF((self.width()-size)/2, (self.height()-size)/2, size, size)

    def paintEvent(self, event):
        style_painter=QPainter(self);_settings_button_surface(self,style_painter);style_painter.end()
        ink = "#c6c6c6" if self.dark else "#595959"
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 18 18"><path d="m1.5 1.5 15 15m0-15-15 15" fill="none" stroke="{ink}" stroke-width="1.6" stroke-linecap="round"/></svg>'
        painter = QPainter(self)
        if self._keyboard_focus and self.hasFocus():
            paint_rounded_surface(painter,QRectF(self.rect()).adjusted(2,2,-2,-2),8,QColor(Qt.transparent),QColor(ui_colors('dark' if self.dark else 'light')['ring']))
        if not self.isEnabled(): painter.setOpacity(.45)
        QSvgRenderer(QByteArray(svg.encode("utf8"))).render(painter, self.glyph_rect)

    def focusInEvent(self, event):
        self._keyboard_focus = event.reason() in (Qt.FocusReason.TabFocusReason,
                                                  Qt.FocusReason.BacktabFocusReason,
                                                  Qt.FocusReason.ShortcutFocusReason)
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event):
        self._keyboard_focus = False
        super().focusOutEvent(event)
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._keyboard_focus = False
            self.update()
        super().mousePressEvent(event)


class SettingsTitleBar(QWidget):
    """Move the frameless settings window from its title area."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("settingsTitleBar")
        self.setFixedHeight(40)
        self._drag_offset = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint()-self.window().pos()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.window().move(event.globalPosition().toPoint()-self._drag_offset)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def hideEvent(self, event):
        self._drag_offset = None
        super().hideEvent(event)


def _serialized_preferences(method):
    @wraps(method)
    def invoke(self,*args,**kwargs):
        with self._write_lock:return method(self,*args,**kwargs)
    return invoke


class SettingsStore(QObject):
    changed = Signal()
    _worker_changed = Signal()

    @property
    def translation_enabled(self):return self._data['translation_enabled']

    @property
    def live_editor_translation_enabled(self):return self._data['live_editor_translation_enabled']

    @property
    def translation_target(self):return self._data['translation_target']

    @property
    def translation_rules(self):return dict(self._data['translation_rules'])

    def __init__(self, base: Path, parent: QObject | None = None):
        super().__init__(parent)
        self._write_lock=threading.RLock()
        self._worker_changed.connect(self.changed.emit,Qt.QueuedConnection)
        self._preference_writer=None
        self._clipboard_history_storage=None
        self.base = Path(base).resolve()
        self.path = self.base / "settings.json"
        from magnetic_settings import defaults as magnetic_defaults
        self._data = {"theme": "light", "accent_color":"#000000", "capture_dir": str(self.base / "saved"), "autostart": True,
                      "capture_mode": "reference", "keep_empty_handle": True,
                      "sync_upload_enabled": True, "sync_receive_enabled": True,
                      "clipboard_sync_enabled": True, "clipboard_notice_seen": False, "clipboard_success_notice": True,
                      "clipboard_history_enabled": True, "clipboard_history_dir": str(self.base),
                      "video_link_prompt": True, "video_download_dir": str(self.base / "videos"),
                      "translation_enabled": True, "translation_target": "zh",
                      "live_editor_translation_enabled": False,
                      "translation_rules": {},
                      "trigger_view": "compact", "shake_sensitivity": DEFAULT_SHAKE_SENSITIVITY,
                      "view_mode": "list", "shelf_shortcut": SHELF_SHORTCUT,
                      "overview_shortcut": OVERVIEW_SHORTCUT, "dock_edge": "right",
                      "dock_position": 8, "dock_length": 76, "dock_thickness": 8,
                      "trigger_visible": True, "dock_color": "#567daf", "dock_opacity": 100,
                      "startup_initialized": False, "display_triggers": {}, "automatic_updates": True,
                      "lan_receive_dir": str(Path.home() / "Downloads"),
                      "magnetic_edges": magnetic_defaults()}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                from magnetic_settings import validate as validate_magnetic
                try:self._data['magnetic_edges']=validate_magnetic(data.get('magnetic_edges',{}))
                except ValueError:pass
                from display_triggers import validate_profiles
                try:self._data['display_triggers']=validate_profiles(data.get('display_triggers',{}))
                except ValueError:pass
                if data.get("theme") in ("light", "dark"):
                    self._data["theme"] = data["theme"]
                from theme_accent import normalize
                if isinstance(data.get('accent_color'),str) and re.fullmatch(r'#[0-9a-fA-F]{6}',data['accent_color']):
                    self._data['accent_color']=normalize(data['accent_color'])
                directory = data.get("capture_dir")
                if isinstance(directory, str) and directory.strip():
                    candidate = Path(os.path.expandvars(directory)).expanduser()
                    if candidate.is_absolute():
                        self._data["capture_dir"] = str(candidate)
                lan_directory = data.get("lan_receive_dir")
                history_directory=data.get('clipboard_history_dir')
                if isinstance(history_directory,str) and Path(history_directory).is_absolute():
                    self._data['clipboard_history_dir']=history_directory
                if isinstance(lan_directory, str) and lan_directory.strip():
                    candidate = Path(os.path.expandvars(lan_directory)).expanduser()
                    if candidate.is_absolute():
                        self._data["lan_receive_dir"] = str(candidate)
                if isinstance(data.get("autostart"), bool):
                    self._data["autostart"] = data["autostart"]
                video_directory=data.get('video_download_dir')
                if isinstance(video_directory,str) and video_directory.strip():
                    candidate=Path(os.path.expandvars(video_directory)).expanduser()
                    if candidate.is_absolute():self._data['video_download_dir']=str(candidate)
                from translation_languages import TARGETS, translation_rules
                try:self._data['translation_rules']=translation_rules(data.get('translation_rules',{}))
                except ValueError:self._data['translation_rules']={}
                target=data.get('translation_target')
                if isinstance(target,str) and target in TARGETS:self._data['translation_target']=target
                for name in ("sync_upload_enabled", "sync_receive_enabled", "clipboard_sync_enabled", "clipboard_notice_seen", "clipboard_success_notice", "clipboard_history_enabled", "automatic_updates", "video_link_prompt", "translation_enabled", "live_editor_translation_enabled"):
                    if isinstance(data.get(name), bool):
                        self._data[name] = data[name]
                if data.get("capture_mode") in CAPTURE_MODES:
                    self._data["capture_mode"] = data["capture_mode"]
                if isinstance(data.get("keep_empty_handle"), bool):
                    self._data["keep_empty_handle"] = data["keep_empty_handle"]
                if data.get("trigger_view") in TRIGGER_VIEWS:
                    self._data["trigger_view"] = data["trigger_view"]
                sensitivity = data.get("shake_sensitivity")
                if type(sensitivity) is int and 1 <= sensitivity <= 100:
                    self._data["shake_sensitivity"] = sensitivity
                self._data["startup_initialized"] = bool(data.get("startup_initialized", "autostart" in data))
                if data.get("view_mode") in ("list", "icons"):
                    self._data["view_mode"] = data["view_mode"]
                if data.get("dock_edge") in DOCK_EDGES:
                    self._data["dock_edge"] = data["dock_edge"]
                if isinstance(data.get("trigger_visible"), bool):
                    self._data["trigger_visible"] = data["trigger_visible"]
                if isinstance(data.get("dock_color"), str) and re.fullmatch(r"#[0-9a-fA-F]{6}", data["dock_color"]):
                    self._data["dock_color"] = data["dock_color"].lower()
                for name, (minimum, maximum) in DOCK_RANGES.items():
                    value = data.get(name)
                    if type(value) is int and minimum <= value <= maximum:
                        self._data[name] = value
                for name in ("shelf_shortcut", "overview_shortcut"):
                    if name in data:
                        try:
                            self._data[name] = normalize_shortcut(data[name])
                        except ValueError:
                            pass
                if self._data["shelf_shortcut"] == self._data["overview_shortcut"]:
                    self._data["shelf_shortcut"] = SHELF_SHORTCUT
                    self._data["overview_shortcut"] = OVERVIEW_SHORTCUT
        except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
            pass

    @property
    def theme(self) -> str:
        return self._data["theme"]

    @property
    def accent_color(self):return self._data['accent_color']

    @property
    def magnetic_edges(self):
        from copy import deepcopy
        return deepcopy(self._data['magnetic_edges'])

    @property
    def capture_dir(self) -> Path:
        return Path(self._data["capture_dir"])

    @property
    def lan_receive_dir(self) -> Path:
        return Path(self._data["lan_receive_dir"])

    @_serialized_preferences
    def set_lan_receive_dir(self, directory):
        candidate = dict(self._data)
        candidate["lan_receive_dir"] = str(self._validate_directory(directory))
        if candidate != self._data:
            self._commit(candidate)

    @property
    def capture_mode(self) -> str:
        return self._data["capture_mode"]

    @property
    def keep_empty_handle(self) -> bool:
        return self._data["keep_empty_handle"]

    @property
    def sync_upload_enabled(self) -> bool:
        return self._data["sync_upload_enabled"]

    @property
    def clipboard_sync_enabled(self) -> bool:
        return self._data["clipboard_sync_enabled"]

    @property
    def video_link_prompt(self):return self._data['video_link_prompt']

    @property
    def video_download_dir(self):return self._data['video_download_dir']

    @property
    def automatic_updates(self):
        return self._data["automatic_updates"]

    @property
    def display_triggers(self):
        return {key:dict(row) for key,row in self._data['display_triggers'].items()}

    @property
    def clipboard_success_notice(self) -> bool:
        return self._data["clipboard_success_notice"]

    @property
    def clipboard_history_enabled(self) -> bool:
        return self._data["clipboard_history_enabled"]

    @property
    def clipboard_history_dir(self) -> str:
        return self._data['clipboard_history_dir']

    @_serialized_preferences
    def clipboard_history_storage(self):
        if self._clipboard_history_storage is None:
            from clipboard_history_store import ClipboardHistoryStore
            self._clipboard_history_storage=ClipboardHistoryStore(self.clipboard_history_dir,
                profile_root=self.base,include_file_references=sys.platform!='darwin')
        return self._clipboard_history_storage

    @property
    def clipboard_notice_seen(self) -> bool:
        return self._data["clipboard_notice_seen"]

    @property
    def sync_receive_enabled(self) -> bool:
        return self._data["sync_receive_enabled"]

    @property
    def trigger_view(self) -> str:
        return self._data["trigger_view"]

    @property
    def shake_sensitivity(self) -> int:
        return self._data["shake_sensitivity"]

    @property
    def autostart(self) -> bool:
        return self._data["autostart"]

    @property
    def view_mode(self) -> str:
        return self._data["view_mode"]

    @property
    def shelf_shortcut(self) -> str:
        return self._data["shelf_shortcut"]

    @property
    def overview_shortcut(self) -> str:
        return self._data["overview_shortcut"]

    @property
    def dock_edge(self) -> str:
        return self._data["dock_edge"]

    @property
    def dock_position(self) -> int:
        """Start of the trigger region, as percent of its available edge travel."""
        return self._data["dock_position"]

    @property
    def dock_length(self) -> int:
        """Trigger length in device-independent pixels, along the edge."""
        return self._data["dock_length"]

    @property
    def dock_thickness(self) -> int:
        """Trigger depth in device-independent pixels, into the screen."""
        return self._data["dock_thickness"]

    @property
    def trigger_visible(self) -> bool:
        return self._data["trigger_visible"]

    @property
    def dock_color(self) -> str:
        return self._data["dock_color"]

    @property
    def dock_opacity(self) -> int:
        return self._data["dock_opacity"]

    @_serialized_preferences
    def reconcile_startup(self) -> bool:
        """Repair a missing or moved own login item without clearing OS blocks."""
        if not _startup_runtime_allowed() or not self.autostart:
            return False
        status = self.startup_status()
        if not status.supported or status.blocked:
            return False
        candidate = dict(self._data, startup_initialized=True)
        return self._commit(candidate, _startup_registration(True))

    def startup_status(self):
        return _startup_manager().status()

    @staticmethod
    def _validate_directory(value) -> Path:
        if not isinstance(value, (str, Path)) or not str(value).strip():
            raise ValueError("请选择内容保存位置。")
        directory = Path(os.path.expandvars(str(value).strip())).expanduser()
        if not directory.is_absolute():
            raise ValueError("保存位置需要使用完整路径，例如 D:\\FlickDock。")
        if directory.exists() and not directory.is_dir():
            raise ValueError("所选位置是文件，请选择一个文件夹。")
        try:
            directory.mkdir(parents=True, exist_ok=True)
            probe = directory / (".flickdock-write-" + uuid4().hex)
            try:
                with probe.open("xb") as stream:
                    stream.write(b"")
            finally:
                if probe.exists():
                    probe.unlink()
        except OSError as error:
            raise ValueError("无法写入这个文件夹，请选择可写入的位置。") from error
        return directory.resolve()

    def update(self, *, clipboard_history_dir=None, **values) -> bool:
        if clipboard_history_dir is None:
            return self._update_values(**values)
        directory=self._validate_directory(clipboard_history_dir)
        # The bulk copy only locks history I/O. A tray or shelf preference
        # changed on the GUI thread can commit while the disk worker is copying.
        return self.clipboard_history_storage().relocate(directory,
            lambda:self._update_values(clipboard_history_dir=str(directory),**values))

    @_serialized_preferences
    def _update_values(self, *, theme=None, accent_color=None, capture_dir=None, autostart=None, view_mode=None,
               shelf_shortcut=None, overview_shortcut=None, dock_edge=None,
               dock_position=None, dock_length=None, dock_thickness=None,
               trigger_visible=None, dock_color=None, dock_opacity=None,
               capture_mode=None, keep_empty_handle=None, trigger_view=None,
               shake_sensitivity=None, sync_upload_enabled=None, translation_enabled=None, translation_target=None,
               translation_rules=None, live_editor_translation_enabled=None,
               sync_receive_enabled=None, clipboard_sync_enabled=None, clipboard_notice_seen=None, clipboard_success_notice=None,
               clipboard_history_enabled=None, clipboard_history_dir=None, display_triggers=None, automatic_updates=None, video_link_prompt=None, video_download_dir=None, magnetic_edges=None) -> bool:
        candidate = dict(self._data)
        if magnetic_edges is not None:
            from magnetic_settings import validate as validate_magnetic
            candidate['magnetic_edges']=validate_magnetic(magnetic_edges)
        if accent_color is not None:
            from theme_accent import normalize
            candidate['accent_color']=normalize(accent_color)
        if translation_rules is not None:
            from translation_languages import translation_rules as validate_rules
            candidate['translation_rules']=validate_rules(translation_rules)
        if translation_target is not None:
            from translation_languages import TARGETS
            if translation_target not in TARGETS:raise ValueError('请选择有效的翻译目标语言。')
            candidate['translation_target']=translation_target
        if display_triggers is not None:
            from display_triggers import validate_profiles
            candidate['display_triggers']=validate_profiles(display_triggers)
        if theme is not None:
            if theme not in ("light", "dark"):
                raise ValueError("请选择浅色或暗色外观。")
            candidate["theme"] = theme
        if capture_dir is not None:
            candidate["capture_dir"] = str(self._validate_directory(capture_dir))
        if video_download_dir is not None:
            candidate['video_download_dir']=str(self._validate_directory(video_download_dir))
        if clipboard_history_dir is not None:
            candidate['clipboard_history_dir']=clipboard_history_dir
        if capture_mode is not None:
            if capture_mode not in CAPTURE_MODES:
                raise ValueError("请选择快捷方式或复制到保存位置。")
            candidate["capture_mode"] = capture_mode
        if keep_empty_handle is not None:
            if not isinstance(keep_empty_handle, bool):
                raise ValueError("空搁架显示入口需要为开启或关闭。")
            candidate["keep_empty_handle"] = keep_empty_handle
        for name, value in (("sync_upload_enabled", sync_upload_enabled),
                            ("sync_receive_enabled", sync_receive_enabled),
                            ("clipboard_sync_enabled", clipboard_sync_enabled),
                            ("clipboard_notice_seen", clipboard_notice_seen),
                            ("clipboard_success_notice", clipboard_success_notice),
                            ("clipboard_history_enabled",clipboard_history_enabled),
                            ("video_link_prompt", video_link_prompt),
                            ("translation_enabled", translation_enabled),
                            ("live_editor_translation_enabled", live_editor_translation_enabled),
                            ("automatic_updates", automatic_updates)):
            if value is not None:
                if not isinstance(value, bool):
                    raise ValueError("云同步选项需要为开启或关闭。")
                candidate[name] = value
        if trigger_view is not None:
            if trigger_view not in TRIGGER_VIEWS:
                raise ValueError("请选择触发后显示小搁架或内容总览。")
            candidate["trigger_view"] = trigger_view
        if shake_sensitivity is not None:
            if type(shake_sensitivity) is not int or not 1 <= shake_sensitivity <= 100:
                raise ValueError("摇动灵敏度需要为 1–100 之间的整数。")
            candidate["shake_sensitivity"] = shake_sensitivity
        if autostart is not None:
            if not isinstance(autostart, bool):
                raise ValueError("自启动选项需要为开启或关闭。")
            candidate["autostart"] = autostart
        if view_mode is not None:
            if view_mode not in ("list", "icons"):
                raise ValueError("请选择列表或卡片视图。")
            candidate["view_mode"] = view_mode
        if dock_edge is not None:
            if dock_edge not in DOCK_EDGES:
                raise ValueError("请选择左侧、右侧、顶部或底部停靠。")
            candidate["dock_edge"] = dock_edge
        if trigger_visible is not None:
            if not isinstance(trigger_visible, bool):
                raise ValueError("显示触发区域需要为开启或关闭。")
            candidate["trigger_visible"] = trigger_visible
        if dock_color is not None:
            if not isinstance(dock_color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", dock_color):
                raise ValueError("请选择有效的触发区颜色。")
            candidate["dock_color"] = dock_color.lower()
        for name, value in (("dock_position", dock_position), ("dock_length", dock_length),
                            ("dock_thickness", dock_thickness), ("dock_opacity", dock_opacity)):
            if value is None:
                continue
            minimum, maximum = DOCK_RANGES[name]
            if type(value) is not int or not minimum <= value <= maximum:
                label = {"dock_position": "边缘位置", "dock_length": "触发区长度", "dock_thickness": "触发区厚度", "dock_opacity": "不透明度"}[name]
                raise ValueError(f"{label}需要为 {minimum}–{maximum} 之间的整数。")
            candidate[name] = value
        if shelf_shortcut is not None:
            candidate["shelf_shortcut"] = normalize_shortcut(shelf_shortcut)
        if overview_shortcut is not None:
            candidate["overview_shortcut"] = normalize_shortcut(overview_shortcut)
        if candidate["shelf_shortcut"] == candidate["overview_shortcut"]:
            raise ValueError("打开搁架和打开总览需要使用不同的快捷键。")
        startup_requested = autostart is not None and _startup_runtime_allowed()
        if candidate == self._data and not startup_requested:
            return False
        if startup_requested:
            candidate["startup_initialized"] = True
        changed = candidate != self._data
        startup_changed=self._commit(candidate,
            _startup_registration(candidate["autostart"]) if startup_requested else _NO_STARTUP_CHANGE,
            startup_explicit=startup_requested)
        return changed or startup_changed

    def _commit(self, candidate, startup_value=_NO_STARTUP_CHANGE, *, startup_explicit=False):
        self.base.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(".settings-" + uuid4().hex + ".tmp")
        startup_backend = None
        startup_snapshot = None
        startup_changed = False
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump({"version": 1, **candidate}, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            if startup_value is not _NO_STARTUP_CHANGE:
                manager = _startup_manager()
                status = manager.status()
                if not status.supported:
                    raise OSError(status.reason)
                startup_backend = manager.backend
                startup_snapshot = (startup_backend.read(), startup_backend.read_approval())
                status = manager.reconcile(candidate["autostart"], explicit=startup_explicit)
                startup_changed = status.changed
                if status.enabled != candidate["autostart"]:
                    raise OSError(status.reason or "登录启动未能保存，请重试。")
            if candidate['clipboard_history_dir']!=self.clipboard_history_dir:
                from clipboard_history_store import replace_history_file
                replace_history_file(temporary,self.path)
            else:
                os.replace(temporary, self.path)
        except Exception:
            if startup_changed and startup_backend is not None and startup_snapshot is not None:
                startup_backend.write(startup_snapshot[0])
                startup_backend.write_approval(startup_snapshot[1])
            raise
        finally:
            if temporary.exists():
                temporary.unlink()
        self._data = candidate
        if QThread.currentThread()==self.thread():self.changed.emit()
        else:self._worker_changed.emit()
        return startup_changed

    def preference_writer(self):
        if self._preference_writer is None:
            from settings_live import PreferenceWriter
            self._preference_writer=PreferenceWriter(self)
        return self._preference_writer


class ThirdPartyDialog(QDialog):
    """An offline, selectable reader for the application's bundled licenses."""
    def __init__(self, parent=None, theme="light"):
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowCloseButtonHint)
        self.setObjectName("flickdockLicenses")
        self.setWindowTitle("FlickDock · 第三方许可")
        self.setModal(False)
        self.setMinimumSize(520, 440)
        self.resize(680, 620)
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(14)
        title = QLabel("第三方许可", self)
        title.setObjectName("licenseTitle")
        root.addWidget(title)
        self.document_combo = SettingsComboBox(self)
        self.document_combo.setAccessibleName("许可文档")
        resource_root = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
        for label, relative in (
            ("组件说明", "THIRD_PARTY_NOTICES.md"),
            ("Qt / PySide6 · LGPL 3.0", "licenses/LGPL-3.0.txt"),
            ("GPL 3.0", "licenses/GPL-3.0.txt"),
            ("Python", "licenses/Python-LICENSE.txt"),
            ("PyInstaller", "licenses/PyInstaller-COPYING.txt"),
        ):
            self.document_combo.addItem(label, str(resource_root / relative))
        root.addWidget(self.document_combo)
        self.license_text = QPlainTextEdit(self)
        self.license_text.setReadOnly(True)
        self.license_text.setAcceptDrops(False)
        self.license_text.setAccessibleName("许可全文")
        root.addWidget(self.license_text, 1)
        footer = QHBoxLayout()
        footer.addStretch()
        close = _SettingsButton("关闭", self)
        close.setMinimumSize(82, 36)
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        root.addLayout(footer)
        self.document_combo.currentIndexChanged.connect(self._load_document)
        self._load_document()
        self.apply_theme(theme)

    def _load_document(self):
        path = Path(self.document_combo.currentData())
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            text = "安装目录中缺少这份许可文档，请重新安装 FlickDock。\n\n" + path.name
        self.license_text.setPlainText(text)

    def apply_theme(self, theme):
        dark = theme == "dark"
        self.document_combo.dark = dark
        self.document_combo.update()
        from native_ui_common import colors
        c=colors(theme)
        background,surface,ink,hover=c['dialog_surface'],c['card'],c['text'],c['hover']
        self.setStyleSheet(f"""
            QDialog#flickdockLicenses {{background:{background};color:{ink};}}
            QDialog#flickdockLicenses QLabel {{color:{ink};background:transparent;font-size:13px;}}
            QDialog#flickdockLicenses QLabel#licenseTitle {{font-size:21px;font-weight:600;}}
            QDialog#flickdockLicenses QPlainTextEdit {{background:{surface};color:{ink};border:1px solid {c['border']};border-radius:{c['radius_card']}px;padding:12px;font-size:12px;selection-background-color:{c['action']};selection-color:{c['on_action']};}}
            QDialog#flickdockLicenses QComboBox, QDialog#flickdockLicenses QPushButton {{background:{surface};color:{ink};border:1px solid transparent;border-radius:{c['radius_control']}px;padding:7px 10px;font-size:12px;}}
            QDialog#flickdockLicenses QComboBox QAbstractItemView {{background:{surface};color:{ink};selection-background-color:{hover};selection-color:{ink};}}
            QDialog#flickdockLicenses QComboBox::drop-down {{border:0;width:28px;}}
            QDialog#flickdockLicenses QComboBox::down-arrow {{image:none;}}
            QDialog#flickdockLicenses QPushButton:hover {{background:{hover};}}
            QDialog#flickdockLicenses QPushButton:pressed {{background:{c['selected']};}}
            QDialog#flickdockLicenses QPushButton[keyboardFocus="true"] {{border:1px solid {c['link']};}}
        """)


class ModalScrollArea(QScrollArea):
    def ensureWidgetVisible(self,widget,xmargin=50,ymargin=50):
        super().ensureWidgetVisible(widget,xmargin,ymargin)
        # Qt follows a line edit's cursor rectangle. A custom field's full
        # rounded border must remain visible as well, including on Cocoa.
        if widget is None or self.widget() is None or not self.widget().isAncestorOf(widget):return
        point=widget.mapTo(self.viewport(),QPoint())
        margin=max(0,min(ymargin,(self.viewport().height()-widget.height())//2))
        top,bottom=point.y(),point.y()+widget.height()
        bar=self.verticalScrollBar()
        if top<margin:bar.setValue(bar.value()+top-margin)
        elif bottom>self.viewport().height()-margin:
            bar.setValue(bar.value()+bottom-self.viewport().height()+margin)


class ReferenceModalDialog(QDialog):
    """A source-sized rounded surface with transparent shadow gutters.

    Paint the backing explicitly: a stylesheet radius alone does not make a
    top-level QWidget's native rectangular backing transparent on both OSes.
    """
    def __init__(self, parent=None, *, surface_width=390, modal=False, animate=True, utility_chrome=False):
        flags=Qt.WindowType.Dialog|Qt.WindowType.FramelessWindowHint
        if utility_chrome:
            from window_chrome import utility_window_flags
            flags=utility_window_flags(flags)
        super().__init__(parent,flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAutoFillBackground(False)
        self.setModal(modal)
        self._surface_dark=False
        self._shadow_cache=OrderedDict()
        self._natural_surface_width=surface_width
        _m = 22
        outer=QVBoxLayout(self);outer.setContentsMargins(_m,_m,_m,_m);outer.setSpacing(0)
        self.surface=QFrame(self);self.surface.setObjectName('referenceModalSurface')
        self.surface.setAutoFillBackground(False)
        outer.addWidget(self.surface)
        surface_layout=QVBoxLayout(self.surface);surface_layout.setContentsMargins(0,0,0,0)
        self.scroll=ModalScrollArea(self.surface);self.scroll.setWidgetResizable(True)
        self.scroll.setProperty('scrollBackdropRole','window_backdrop')
        self.scroll.setVerticalScrollBar(RoundedScrollBar(Qt.Vertical,self.scroll,thumb_color='rgba(142,142,147,90)'))
        self.scroll.setFrameShape(QFrame.Shape.NoFrame);self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet('QScrollArea{background:transparent;border:0;} QScrollArea>QWidget>QWidget{background:transparent;} QScrollBar:vertical{width:6px;background:transparent;} QScrollBar::handle:vertical{background:transparent;min-height:20px;} QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;} QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:transparent;}')
        self.body=QWidget(self.scroll);self.scroll.setWidget(self.body);surface_layout.addWidget(self.scroll)
        self.body_layout=QVBoxLayout(self.body)
        self.body_layout.setSizeConstraints(QLayout.SizeConstraint.SetNoConstraint,QLayout.SizeConstraint.SetMinimumSize)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self.body_layout.setContentsMargins(20,20,20,20);self.body_layout.setSpacing(16)
        self._fit_timer=QTimer(self);self._fit_timer.setSingleShot(True);self._fit_timer.timeout.connect(self.adjustSize)
        self.body.installEventFilter(self)
        if parent is not None:self.setFont(parent.font())
        # Establish the natural width even before the first show/layout pass;
        # subsequent fits can shrink it to the current screen.
        self.resize(surface_width+40,120);outer.activate()
        from ui_transitions import WindowFade
        self._window_fade=WindowFade(self,motion=animate)

    def done(self,result):
        if self._window_fade.defer_done(result,self.done):return
        super().done(result)

    def show(self):
        self._window_fade.reopen();super().show()

    def _available_geometry(self):
        owner=self.parentWidget().window() if self.parentWidget() else None
        screen=screen_for_widget(owner) if owner else QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen else QRect(0,0,1024,768)

    def sizeHint(self):
        if not hasattr(self,'body_layout'):return super().sizeHint()
        width=min(self._natural_surface_width+40,max(1,self._available_geometry().width()-16))
        height=max(self.body_layout.sizeHint().height(),self.body_layout.totalHeightForWidth(max(1,width-40)))+40
        return QSize(width,height)

    def adjustSize(self):
        if not hasattr(self,'body_layout'):return super().adjustSize()
        for control in self.body.findChildren(QWidget):
            if isinstance(control,(QLineEdit,QPushButton)):
                control.installEventFilter(self)
                if not control.testAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect):
                    control.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect,True)
                    control.updateGeometry();self.body_layout.invalidate()
        hint=self.sizeHint();available=self._available_geometry()
        size=QSize(hint.width(),min(hint.height(),max(1,available.height()-16)))
        if self.size()!=size:self.resize(size)

    def eventFilter(self,watched,event):
        if watched is self.body and event.type()==QEvent.Type.LayoutRequest and not self._fit_timer.isActive():
            self._fit_timer.start(0)
        if event.type()==QEvent.Type.FocusIn and isinstance(watched,(QLineEdit,QPushButton)):
            from qt_lifetime import later
            later(0,self.scroll,lambda scroll,control,dialog:
                  scroll.ensureWidgetVisible(control,12,12) if control.hasFocus() and dialog.isVisible() else None,
                  watched,self)
        return super().eventFilter(watched,event)

    def set_surface_theme(self, theme):
        self._surface_dark=theme=='dark';self.update()

    def paintEvent(self, event):
        painter=QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode_Source);painter.fillRect(self.rect(),Qt.transparent)
        painter.setCompositionMode(QPainter.CompositionMode_SourceOver)
        rect=QRectF(self.surface.geometry())
        color=QColor(0,0,0,52 if self._surface_dark else 36)
        paint_surface_shadow(painter,rect,self._shadow_cache,28,QPoint(0,4),color)
        c=ui_colors('dark' if self._surface_dark else 'light')
        fill=qss_color(c['window_backdrop'])
        paint_rounded_surface(painter,rect,RADIUS_WINDOW_PX,fill,
                              qss_color(c['glass_border']))

    def showEvent(self, event):
        self.adjustSize();self.scroll.verticalScrollBar().setValue(0)
        owner=self.parentWidget().window() if self.parentWidget() else None
        if owner is not None and owner is not self:
            owner.winId();self.winId()
            if self.windowHandle() and owner.windowHandle():
                self.windowHandle().setTransientParent(owner.windowHandle())
            center=owner.frameGeometry().center()
            target=center-QPoint(self.width()//2,self.height()//2)
            screen=screen_for_widget(owner)
            if screen is not None:
                available=screen.availableGeometry()
                target.setX(max(available.left(),min(target.x(),available.right()-self.width()+1)))
                target.setY(max(available.top(),min(target.y(),available.bottom()-self.height()+1)))
            self.move(target)
        super().showEvent(event)
        remove_host_window_shadow(self)


class AuthorDialog(ReferenceModalDialog):
    def __init__(self, parent=None, theme="light"):
        super().__init__(parent, surface_width=400)
        self.setObjectName("flickdockAuthor")
        self.setWindowTitle("FlickDock · Author @Roger")
        self.setModal(False)
        self.license_dialog = None
        root = self.body_layout
        header=QHBoxLayout();title = QLabel("关于 FlickDock", self)
        title.setObjectName("authorTitle")
        header.addWidget(title,1)
        close=SettingsCloseButton(self,glyph_size=14);self.header_close=close;close.setObjectName('authorClose');close.setFixedSize(24,24);close.clicked.connect(self.accept);header.addWidget(close);root.addLayout(header)
        identity=QHBoxLayout();identity.setSpacing(14)
        logo=QLabel(self);logo.setFixedSize(48,48);logo.setPixmap(QIcon(str(Path(__file__).with_name('flickdock.ico'))).pixmap(48,48));identity.addWidget(logo)
        identity_text=QVBoxLayout();identity_text.setSpacing(2)
        product=QLabel('FlickDock 桌面内容搁架',self);product.setObjectName('authorProduct');identity_text.addWidget(product)
        self.author_label = QLabel("Author @Roger", self)
        self.author_label.setObjectName("authorName")
        self.author_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        identity_text.addWidget(QLabel(f'版本 {APP_VERSION}',self));identity_text.addWidget(self.author_label);identity.addLayout(identity_text,1);root.addLayout(identity)
        root.addWidget(QLabel('第三方开源许可 (Third-Party Licenses)：',self))
        summary=QLabel('• Qt 6 / PySide6 — LGPL v3 / GPL v3 License\n\n• OpenSSL 3.x — Apache License 2.0\n\n• Inno Setup — Inno Setup License',self)
        summary.setObjectName('authorLicenseSummary');summary.setWordWrap(True);root.addWidget(summary)
        footer = QHBoxLayout()
        self.licenses_button = _SettingsButton("完整许可", self)
        self.licenses_button.setMinimumHeight(28)
        self.licenses_button.clicked.connect(self.show_licenses)
        footer.addWidget(self.licenses_button)
        footer.addStretch()
        close = _SettingsButton("完成", self)
        close.setObjectName('authorDone');close.setMinimumSize(64,28)
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        root.addLayout(footer)
        self.apply_theme(theme)

    def show_licenses(self):
        if self.license_dialog is None:
            self.license_dialog = ThirdPartyDialog(self, self._theme)
        self.license_dialog.apply_theme(self._theme)
        self.license_dialog.show()
        self.license_dialog.raise_()
        self.license_dialog.activateWindow()
        return self.license_dialog

    def apply_theme(self, theme):
        self._theme = theme
        self.set_surface_theme(theme)
        dark = theme == "dark"
        background = ui_colors(theme)['surface']
        surface = ui_colors(theme)['card']
        from native_ui_common import colors
        c=colors(theme)
        ink,secondary,edge,hover=(c[k] for k in ('text','secondary','border','hover'))
        self.setStyleSheet(f"""
            QDialog#flickdockAuthor,QDialog#flickdockAuthor QFrame#referenceModalSurface {{background:transparent;color:{ink};border:0;}}
            QDialog#flickdockAuthor QLabel {{background:transparent;color:{ink};font-size:11px;}}
            QDialog#flickdockAuthor QLabel#authorTitle,QDialog#flickdockAuthor QLabel#authorProduct {{font-size:13px;font-weight:600;}}
            QDialog#flickdockAuthor QLabel#authorName {{font-size:11px;color:{secondary};}}
            QDialog#flickdockAuthor QLabel#authorLicenseSummary {{font-size:10px;background:{surface};border:0;border-radius:{c['radius_card']}px;padding:12px;}}
            QDialog#flickdockAuthor QPushButton {{background:{surface};color:{ink};border:0;border-radius:{c['radius_control']}px;padding:6px 12px;font-size:11px;}}
            QDialog#flickdockAuthor QPushButton#authorClose {{background:transparent;border-radius:8px;padding:0;}}
            QDialog#flickdockAuthor QPushButton#authorDone {{background:{c['action']};color:{c['on_action']};}}
            QDialog#flickdockAuthor QPushButton#authorDone:hover {{background:{c['action_hover']};}}
            QDialog#flickdockAuthor QPushButton#authorDone:pressed {{background:{c['action_pressed']};}}
            QDialog#flickdockAuthor QPushButton:hover {{background:{hover};}}
            QDialog#flickdockAuthor QPushButton:pressed {{background:{c['selected']};}}
            QDialog#flickdockAuthor QPushButton[keyboardFocus="true"] {{border:1px solid {c['ring']};}}
        """)
        self.header_close.dark=dark;self.header_close.update()
        if self.license_dialog is not None:
            self.license_dialog.apply_theme(theme)


class SettingsSurface(QFrame):
    """Antialiased backing for the transparent, frameless settings window."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("settingsSurface")
        self.dark = False

    def paintEvent(self, event):
        painter = QPainter(self)
        c = ui_colors('dark' if self.dark else 'light')
        paint_rounded_surface(painter, self.rect(), RADIUS_WINDOW_PX, qss_color(c['window_backdrop']),
                              qss_color(c['glass_border']))
        painter.end()


class _SettingsScrollBody(QWidget):
    """Opaque document backing so Qt can move already painted pixels."""
    def __init__(self, parent, theme):
        super().__init__(parent)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self._background=qss_color(ui_colors(theme)['window_backdrop'])

    def apply_theme(self, theme):
        background=qss_color(ui_colors(theme)['window_backdrop'])
        if background!=self._background:
            self._background=background
            self.update()

    def paintEvent(self, event):
        painter=QPainter(self)
        painter.fillRect(event.rect(), self._background)
        painter.end()


class _SettingsCard(RoundedSurfaceFrame):
    """Settings section surface without a fractional-DPR QSS outline."""
    def __init__(self,parent=None):
        super().__init__(parent);self.dark=False

    def surface_style(self):
        c=ui_colors('dark' if self.dark else 'light');return c['card'],c['border'],RADIUS_PANEL_PX


class _SettingsRailContainer(RoundedSurfaceFrame):
    """True antialiased 24px rounded Obsidian sidebar host for settings navigation."""
    def __init__(self,parent=None):
        super().__init__(parent,content_inset=0);self.dark=False

    def surface_style(self):
        c=ui_colors('dark' if self.dark else 'light');return c['rail'],None,RADIUS_PANEL_PX


class _MeasuredSettingsItem(QWidgetItem):
    """Use the measured section height when the scroll document lays out its cards."""
    def hasHeightForWidth(self):
        return False


class _MeasuredSettingsFrame(_SettingsCard):
    # The containing settings flow measures these sections explicitly. Do not
    # let QWidgetItem substitute a different nested HFW for their fixed height.
    def hasHeightForWidth(self):return False
    def heightForWidth(self,width):return self.sizeHint().height()


class _SettingsInset(RoundedSurfaceFrame):
    def __init__(self,parent=None):super().__init__(parent,content_inset=0)
    def surface_style(self):
        theme=getattr(self.window(),'_applied_settings_theme','light')
        c=ui_colors(theme)
        return c['subcard'],c['border'],RADIUS_CARD_PX


class _SettingsToggleHolder(QWidget):
    def paintEvent(self,event):
        if self.objectName()=='settingsToggleOption':
            theme=getattr(self.window(),'_applied_settings_theme','light');p=QPainter(self)
            c=ui_colors(theme)
            paint_rounded_surface(p,self.rect(),14,qss_color(c['subcard']),qss_color(c['border']));p.end()


class _SettingsDivider(QWidget):
    """Clean 1px hairline divider between settings rows (1:1 HTML .set-divider)."""
    def __init__(self,parent=None):
        super().__init__(parent);self.setFixedHeight(1)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    def paintEvent(self,event):
        theme=getattr(self.window(),'_applied_settings_theme','light')
        p=QPainter(self);p.fillRect(self.rect(),qss_color(ui_colors(theme)['divider']));p.end()


class _SettingsParamCell(RoundedSurfaceFrame):
    """Bounded parameter cell card (1:1 HTML .param-cell) nested inside subcards."""
    def __init__(self,parent=None,*,role='card',radius=14):
        super().__init__(parent,content_inset=0);self._role=role;self._radius=radius
    def surface_style(self):
        theme=getattr(self.window(),'_applied_settings_theme','light')
        c=ui_colors(theme)
        return c[self._role],c['border'],self._radius


class _SettingsVersionLabel(QLabel):
    def paintEvent(self,event):
        theme=getattr(self.window(),'_applied_settings_theme','light');p=QPainter(self)
        paint_rounded_surface(p,self.rect(),4,qss_color(ui_colors(theme)['control']));p.end()
        super().paintEvent(event)


class SettingsShortcutEdit(QKeySequenceEdit):
    """Native shortcut recorder with an antialiased, pixel-aligned frame."""
    def __init__(self,parent=None):
        super().__init__(parent);self.dark=False
        editor=self.findChild(QLineEdit)
        if editor is not None:editor.installEventFilter(self)

    def eventFilter(self,watched,event):
        if event.type() in (QEvent.FocusIn,QEvent.FocusOut):self.update()
        return super().eventFilter(watched,event)

    def paintEvent(self,event):
        c=ui_colors('dark' if self.dark else 'light')
        focused=QApplication.focusWidget()
        active=self.hasFocus() or focused is not None and self.isAncestorOf(focused)
        edge=QColor('#5D9EEB') if active and self.isEnabled() else qss_color(c['input_border'])
        painter=QPainter(self)
        paint_rounded_surface(painter,self.rect(),8,qss_color(c['input']),edge)
        painter.end();super().paintEvent(event)


class SettingsLineEdit(QLineEdit):
    def __init__(self,parent=None):
        super().__init__(parent);self.dark=False;self.setProperty('settingsRoundedField',True)

    def paintEvent(self,event):
        c=ui_colors('dark' if self.dark else 'light');p=QPainter(self)
        paint_rounded_surface(p,self.rect(),8,qss_color(c['input']),qss_color(c['ring'] if self.hasFocus() else c['input_border']))
        p.end();super().paintEvent(event)


class SettingsDialog(QDialog):
    overview_requested=Signal()
    def show(self):
        self.chrome.prepare_open();self._window_fade.reopen();super().show()

    preview_changed = Signal(object)
    gesture_preview_changed = Signal(object)
    update_requested = Signal()
    diagnostics_requested = Signal()
    dock_requested = Signal()
    mini_requested = Signal()

    def __init__(self, store: SettingsStore, parent=None):
        from window_chrome import utility_window_flags
        super().__init__(parent,utility_window_flags(Qt.WindowType.Dialog|Qt.WindowType.FramelessWindowHint))
        self.store = store
        self.shortcut_validator = None
        self.license_dialog = None
        self.author_dialog = None
        self._loading_values = True
        self._preview_active = False
        self._account_panel = None
        self._lan_panel = None
        self._update_state = "idle"
        self._draft_color = store.dock_color
        self.setObjectName("flickdockSettings")
        self.setWindowTitle("FlickDock 设置")
        font = reference_font()
        font.setPointSize(10)
        self.setFont(font)
        self.setModal(False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumSize(740, 560)
        self.resize(860, 600)
        outer = QVBoxLayout(self)
        _m = 22
        outer.setContentsMargins(_m, _m, _m, _m)
        self.surface = SettingsSurface(self)
        # Paint a cached shadow on the host instead of caching the entire
        # settings subtree in QGraphicsEffect. Native Windows backing stores
        # can otherwise retain a hidden update stripe until the next input.
        self._shadow_cache=OrderedDict()
        outer.addWidget(self.surface)
        root = QVBoxLayout(self.surface)
        root.setContentsMargins(24, 16, 24, 20)
        root.setSpacing(14)
        self.title_bar = SettingsTitleBar(self)
        header = QHBoxLayout(self.title_bar)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        if sys.platform=='darwin':
            from window_chrome import mac_caption_controls
            self.caption_controls=mac_caption_controls(self,self.title_bar)
            header.addWidget(self.caption_controls)
            self.close_button=self.caption_controls.buttons['close']
        title = QLabel("设置", self.title_bar)
        title.setObjectName("settingsTitle")
        title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        header.addWidget(title)
        from reference_widgets import overview_back_button
        self.back_button=overview_back_button(self.title_bar,self.overview_requested.emit);header.addWidget(self.back_button)
        self.version_label = _SettingsVersionLabel(f"v{APP_VERSION}", self.title_bar)
        self.version_label.setObjectName("settingsVersion")
        self.version_label.setAccessibleName("当前版本")
        self.version_label.setToolTip('查看版本更新记录')
        self.version_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.version_label.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.version_label.installEventFilter(self)
        header.addWidget(self.version_label)
        header.addStretch()
        self.update_status_label = QLabel(self.title_bar)
        self.update_status_label.setObjectName("settingsUpdateStatus")
        self.update_status_label.setMaximumWidth(124)
        self.update_status_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        header.addWidget(self.update_status_label)
        self.update_version_label=_SettingsVersionLabel(self.title_bar)
        self.update_version_label.setObjectName('settingsVersion')
        self.update_version_label.setAccessibleName('新版本')
        self.update_version_label.setFixedHeight(20);self.update_version_label.hide()
        header.addWidget(self.update_version_label)
        self.update_button = _SettingsButton("检查更新", self.title_bar)
        self.update_button.setObjectName("settingsUpdate")
        self.update_button.setMinimumSize(96, 36)
        self.update_button.setAutoDefault(False)
        self.update_button.setDefault(False)
        self.update_button.setAccessibleName("检查更新")
        self.update_button.clicked.connect(self.update_requested.emit)
        header.addWidget(self.update_button)
        if sys.platform!='darwin':
            self.close_button = SettingsCloseButton(self.title_bar, glyph_size=14)
            self.close_button.clicked.connect(self.reject)
            header.addWidget(self.close_button)
        root.addWidget(self.title_bar)
        self.update_activity = UpdateActivityBar(self.surface)
        root.addWidget(self.update_activity)
        self.update_notes_area=QScrollArea(self.surface);self.update_notes_area.setWidgetResizable(True)
        self.update_notes_area.setFrameShape(QFrame.Shape.NoFrame)
        self.update_notes_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.update_notes_area.setFixedHeight(104);self.update_notes_area.hide()
        self.update_notes_area.setStyleSheet('QScrollArea{background:transparent;border:0;} QScrollArea>QWidget>QWidget{background:transparent;}')
        self.update_notes_label=QLabel(self.update_notes_area);self.update_notes_label.setWordWrap(True)
        self.update_notes_label.setTextFormat(Qt.TextFormat.PlainText)
        self.update_notes_area.setWidget(self.update_notes_label);root.addWidget(self.update_notes_area)

        scroll = QScrollArea(self)
        scroll.setProperty('scrollBackdropRole','window_backdrop')
        scroll.setVerticalScrollBar(RoundedScrollBar(Qt.Vertical,scroll,
            thumb_color=lambda:'#555555' if getattr(self,'_applied_settings_theme',self.store.theme)=='dark' else '#C8C8C8'))
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setObjectName("settingsScroll")
        scroll.viewport().setObjectName("settingsViewport")
        self.scroll = scroll
        body = _SettingsScrollBody(scroll, store.theme)
        body.setObjectName("settingsBody")
        self.body = body
        body_layout = QVBoxLayout(body)
        self.body_layout = body_layout
        # Keep rounded card strokes clear of the scroll viewport's clip edge.
        # Equal insets also avoid a one-sided border at fractional display scale.
        body_layout.setContentsMargins(4, 2, 4, 8)
        body_layout.setSpacing(14)
        scroll.setWidget(body)
        body.setAutoFillBackground(False)
        root.addWidget(scroll, 1)

        appearance = self._card()
        appearance_layout = QVBoxLayout(appearance)
        appearance_layout.setContentsMargins(16, 14, 16, 14)
        appearance_layout.setSpacing(12)
        appearance_row = QHBoxLayout()
        appearance_row.addWidget(QLabel("外观", appearance), 1)
        self.theme_combo = SettingsComboBox(appearance)
        self.theme_combo.addItem("浅色", "light")
        self.theme_combo.addItem("暗色", "dark")
        self.theme_combo.setMinimumWidth(160)
        self.theme_combo.setAccessibleName("外观")
        appearance_row.addWidget(self.theme_combo)
        appearance_layout.addLayout(appearance_row)
        view_row = QHBoxLayout()
        view_row.addWidget(QLabel("展示方式", appearance), 1)
        self.view_combo = SettingsComboBox(appearance)
        self.view_combo.addItem("列表", "list")
        self.view_combo.addItem("卡片视图", "icons")
        self.view_combo.setMinimumWidth(160)
        self.view_combo.setAccessibleName("展示方式")
        view_row.addWidget(self.view_combo)
        appearance_layout.addLayout(view_row)
        cloud = self._card()
        cloud_layout = QVBoxLayout(cloud)
        cloud_layout.setContentsMargins(16, 14, 16, 14)
        cloud_layout.setSpacing(11)
        cloud_heading = QLabel("云同步", cloud)
        cloud_heading.setObjectName("settingsSection")
        cloud_layout.addWidget(cloud_heading)
        self.sync_upload_checkbox = SettingsToggleSwitch("上传本机搁架到云端", cloud)
        self.sync_receive_checkbox = SettingsToggleSwitch("接收云端与其他设备内容", cloud)
        self.clipboard_sync_checkbox = SettingsToggleSwitch("剪贴板同步", cloud)
        self.clipboard_sync_checkbox.setAccessibleName('剪贴板同步')
        self.clipboard_sync_checkbox.toggled.connect(self._clipboard_sync_changed)
        self.clipboard_success_checkbox=SettingsToggleSwitch('剪贴板复制提示',cloud)
        self.clipboard_success_checkbox.setToolTip('关闭后，同步成功和失败都不弹出复制提示。')
        self.clipboard_success_checkbox.toggled.connect(self._clipboard_success_changed)
        self.clipboard_history_checkbox=SettingsToggleSwitch('剪贴板历史（仅本机）',cloud)
        self.clipboard_history_checkbox.setAccessibleName('剪贴板历史（仅本机）')
        self.clipboard_history_checkbox.toggled.connect(self._clipboard_history_changed)
        self.video_prompt_checkbox=SettingsToggleSwitch('复制视频链接时提示解析',cloud)
        self.video_prompt_checkbox.toggled.connect(self._video_prompt_changed)
        self.sync_upload_checkbox.setAccessibleName("上传本机搁架到云端")
        self.sync_receive_checkbox.setAccessibleName("接收云端与其他设备内容")
        cloud_layout.addWidget(self.sync_upload_checkbox)
        cloud_layout.addWidget(self.sync_receive_checkbox)
        self.sync_upload_checkbox.toggled.connect(self._sync_direction_changed)
        self.sync_receive_checkbox.toggled.connect(self._sync_direction_changed)
        self.dock_card = self._dock_card()
        self.interaction_card = self._interaction_card()
        body_layout.addWidget(self.dock_card)
        body_layout.addWidget(self.interaction_card)
        body_layout.addWidget(appearance)
        body_layout.addWidget(cloud)

        storage = self._card()
        storage_layout = QVBoxLayout(storage)
        storage_layout.setContentsMargins(16, 14, 16, 14)
        storage_layout.setSpacing(10)
        capture_row = QHBoxLayout()
        capture_row.addWidget(QLabel("放入文件", storage), 1)
        self.capture_mode_combo = SettingsComboBox(storage)
        self.capture_mode_combo.addItem("快捷方式", "reference")
        self.capture_mode_combo.addItem("复制到保存位置", "copy")
        self.capture_mode_combo.setMinimumWidth(190)
        self.capture_mode_combo.setAccessibleName("放入文件的方式")
        capture_row.addWidget(self.capture_mode_combo)
        storage_layout.addLayout(capture_row)
        storage_layout.addWidget(QLabel("内容保存位置", storage))
        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        self.folder_edit = SettingsLineEdit(storage)
        self.folder_edit.setObjectName('settingsCapturePath')
        self.folder_edit.setAccessibleName("内容保存位置")
        self.folder_edit.setMinimumHeight(34)
        browse = _SettingsButton("浏览…", storage)
        browse.setMinimumHeight(34)
        browse.setFixedWidth(78)
        browse.clicked.connect(self.choose_directory)
        path_row.addWidget(self.folder_edit, 1)
        path_row.addWidget(browse)
        storage_layout.addLayout(path_row)
        detail = QLabel("快捷方式保留原文件；复制保存到所选位置。", storage)
        detail.setObjectName("settingsDetail")
        detail.setWordWrap(True)
        storage_layout.addWidget(detail)
        body_layout.addWidget(storage)

        shortcuts = self._card()
        shortcuts_layout = QVBoxLayout(shortcuts)
        shortcuts_layout.setContentsMargins(16, 14, 16, 14)
        shortcuts_layout.setSpacing(12)
        shortcut_heading = QLabel("全局快捷键", shortcuts)
        shortcut_heading.setObjectName("settingsSection")
        shortcuts_layout.addWidget(shortcut_heading)
        for name, label in (("shelf", "打开搁架"), ("overview", "鼠标旁打开总览")):
            row = QHBoxLayout()
            row.addWidget(QLabel(label, shortcuts), 1)
            editor = SettingsShortcutEdit(shortcuts)
            editor.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
            editor.setMaximumSequenceLength(1)
            editor.setMinimumHeight(34)
            editor.setFixedWidth(220)
            editor.setAccessibleName(label)
            row.addWidget(editor)
            shortcuts_layout.addLayout(row)
            setattr(self, name + "_shortcut_edit", editor)
        body_layout.addWidget(shortcuts)

        startup = self._card()
        startup_layout = QVBoxLayout(startup)
        startup_layout.setContentsMargins(16, 14, 16, 14)
        self.startup_checkbox = SettingsToggleSwitch("登录时自动启动 FlickDock", startup)
        self.startup_checkbox.setAccessibleName("登录时自动启动 FlickDock")
        startup_layout.addWidget(self.startup_checkbox)
        self.startup_status_label = QLabel(startup)
        self.startup_status_label.setObjectName("settingsDetail")
        self.startup_status_label.setWordWrap(True)
        startup_layout.addWidget(self.startup_status_label)
        body_layout.addWidget(startup)
        body_layout.addStretch()
        self.error_label = QLabel(self)
        self.error_label.setObjectName("settingsError")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        root.addWidget(self.error_label)
        self.update_error_label=QLabel(self.surface)
        self.update_error_label.setObjectName('settingsUpdateError')
        self.update_error_label.setWordWrap(True)
        self.update_error_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.update_error_label.setContentsMargins(24,8,24,8)
        self.update_error_label.hide();root.addWidget(self.update_error_label)
        footer = QHBoxLayout()
        self.author_button = _SettingsButton("Author @Roger", self)
        self.author_button.setObjectName("settingsAuthor")
        self.author_button.setMinimumHeight(36)
        self.author_button.clicked.connect(self.show_author)
        self.licenses_button = self.author_button  # Compatibility for existing callers.
        footer.addWidget(self.author_button)
        footer.addStretch()
        root.addLayout(footer)
        self._build_reference_layout(appearance, cloud, storage, shortcuts, startup)
        self.load_values()
        self._preference_writer=self.store.preference_writer()
        self._preference_writer.completed.connect(self._preferences_completed,Qt.QueuedConnection)
        self._connect_live_preferences()
        self.store.changed.connect(self._sync_direction_controls)
        self.set_update_state("idle")
        for widget in self.findChildren(QWidget):
            widget.installEventFilter(self)
        from window_chrome import WindowChrome
        self.chrome=WindowChrome(self,self.title_bar,self.store,'settings',surface=self.surface)

    @staticmethod
    def _empty_layout(layout):
        while layout.count():
            item=layout.takeAt(0)
            if item.widget():item.widget().hide()
            if item.layout():
                SettingsDialog._empty_layout(item.layout())
                item.layout().deleteLater()

    @staticmethod
    def _show_layout(layout):
        indices=(layout.currentIndex(),) if isinstance(layout,QStackedLayout) else range(layout.count())
        for index in indices:
            if index<0:continue
            item=layout.itemAt(index)
            if item.widget():
                item.widget().show()
                if item.widget().layout():SettingsDialog._show_layout(item.widget().layout())
            elif item.layout():SettingsDialog._show_layout(item.layout())

    def _reference_segment(self, combo, labels):
        """The HTML segmented controls keep the existing combo as their model."""
        combo.hide()
        from ui_transitions import SelectionSurface
        group=SelectionSurface(self.surface,radius=16)
        group.setObjectName('settingsSegment')
        group.set_surface_background('control_hover','control_hover',RADIUS_CARD_PX,stroke_role='border')
        group.set_selection_theme(self.theme_combo.currentData())
        row=QHBoxLayout(group);row.setContentsMargins(*(SEGMENT_INSET_PX,)*4);row.setSpacing(6)
        from PySide6.QtWidgets import QButtonGroup
        from reference_widgets import IconTextButton
        selection=QButtonGroup(group);selection.setExclusive(True)
        buttons=[]
        for index,label in enumerate(labels):
            button=IconTextButton(label,group);button.setObjectName('settingsSegmentButton')
            button.setProperty('referenceTheme',self.theme_combo.currentData())
            button.setProperty('segmentHover',False);button.installEventFilter(self)
            button.setCheckable(True);button.setAutoDefault(False);button.setMinimumHeight(32)
            selection.addButton(button,index)
            if combo is self.theme_combo or combo is self.view_combo:
                from native_ui_common import icon
                glyph=('sun' if index==0 else 'moon') if combo is self.theme_combo else ('list' if index==0 else 'grid')
                button._reference_icon=(glyph,'secondary')
                button.setProperty('alignIconToTextInk',True)
                button.setIcon(icon(glyph,ui_colors(self.theme_combo.currentData())['secondary']))
                button.setIconSize(QSize(15,15))
            button.clicked.connect(lambda _checked=False,i=index:combo.setCurrentIndex(i))
            row.addWidget(button,1);buttons.append(button);group.add_selection_button(button)
        if combo is self.theme_combo:
            self._theme_segment=group
            # Mouse and keyboard activation toggle the pill before updating the
            # combo. Programmatic changes can apply without waiting for a slide.
            combo.currentIndexChanged.connect(self._request_theme)
        def synchronize(*_):
            for i,button in enumerate(buttons):
                button.setChecked(combo.currentIndex()==i)
        combo.currentIndexChanged.connect(synchronize);synchronize()
        return group

    def _reference_toggle(self, control, label, parent):
        holder=_SettingsToggleHolder(parent);row=QHBoxLayout(holder);row.setContentsMargins(0,0,0,0);row.setSpacing(8)
        text=QLabel(label,holder);row.addWidget(text,1)
        text.setWordWrap(True);text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        text.setBuddy(control)
        control.setAccessibleName(label)
        control.setText('');control.setMinimumSize(44,32);control.setMaximumSize(44,32)
        control.setParent(holder);row.addWidget(control)
        return holder

    def _reference_subcard(self, parent):
        panel=_SettingsInset(parent);panel.setObjectName('settingsInset')
        return panel

    def _build_reference_layout(self, appearance, cloud, storage, shortcuts, startup):
        """Transcribe the source's 860×600 form without replacing its data flow."""
        self.resize(892,632)  # 860×600 visible surface plus the existing shadow gutter.
        root=self.surface.layout();self._empty_layout(root)
        root.setContentsMargins(0,0,0,0);root.setSpacing(0)
        header=self.title_bar.layout();header.setContentsMargins(20,0,20,0);header.setSpacing(12)
        self.title_bar.setFixedHeight(55)
        self.version_label.setFixedHeight(20)
        self.update_button.setMinimumSize(0,28);self.update_button.setMaximumHeight(28)
        if sys.platform!='darwin':
            self.close_button.setMinimumSize(28,28);self.close_button.setMaximumSize(28,28)
        root.addWidget(self.title_bar);root.addWidget(self.update_activity)
        root.addWidget(self.update_notes_area)
        navigation_body=QWidget(self.surface);navigation=QHBoxLayout(navigation_body);navigation.setContentsMargins(16,8,12,12);navigation.setSpacing(14)
        self.category_rail=_SettingsRailContainer(navigation_body);self.category_rail.setFixedWidth(164)
        rail_layout=QVBoxLayout(self.category_rail);rail_layout.setContentsMargins(8,10,8,10);rail_layout.setSpacing(0)
        from settings_navigation import AnimatedCategoryList
        self.category_list=AnimatedCategoryList(self.category_rail);self.category_list.setObjectName('settingsCategories')
        self.category_list.setAccessibleName('设置分类');self.category_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        rail_layout.addWidget(self.category_list,1)
        navigation.addWidget(self.category_rail);navigation.addWidget(self.scroll,1);root.addWidget(navigation_body,1)
        # Keep fractional-DPI child borders inside the scrolling viewport,
        # separated from the fixed footer by an opaque surface gutter.
        self.scroll.setViewportMargins(0,0,0,2)
        # Qt reserves six pixels for its scroll bar; the source's overlay
        # scrollbar occupies that space inside the right-hand 20px inset.
        self.body_layout.setContentsMargins(4,4,10,16);self.body_layout.setSpacing(14)
        self._empty_layout(self.body_layout)
        self.account_slot=QWidget(self.body);self.account_slot_layout=QVBoxLayout(self.account_slot)
        self.account_slot_layout.setContentsMargins(0,0,0,0);self.account_slot_layout.setSpacing(0)
        self.account_placeholder=self._card();placeholder=QVBoxLayout(self.account_placeholder)
        placeholder.setContentsMargins(16,16,16,16);placeholder.addWidget(QLabel('账号与同步',self.account_placeholder))
        self.account_slot.setToolTip('登录后可以查看同账号设备、管理登录状态并使用云同步。')
        self.account_slot.setAccessibleDescription(self.account_slot.toolTip())
        self.account_slot_layout.addWidget(self.account_placeholder)
        self._reference_top=self.account_slot;self._reference_appearance=appearance
        self.body_layout.addWidget(self.account_slot);self.body_layout.addWidget(appearance)
        al=appearance.layout();self._empty_layout(al);al.setContentsMargins(18,16,18,18);al.setSpacing(12)
        al.setAlignment(Qt.AlignmentFlag.AlignTop)
        heading=QLabel('外观与视图',appearance);heading.setObjectName('settingsSection');al.addWidget(heading)
        appearance_grid=QGridLayout();appearance_grid.setContentsMargins(0,0,0,0);appearance_grid.setSpacing(12)
        appearance_blocks=[]
        for label,combo,choices in (('主题外观',self.theme_combo,('浅色','暗色')),
                                   ('默认总览布局',self.view_combo,('列表','卡片视图'))):
            block=_SettingsParamCell(appearance,role='subcard',radius=16);block_layout=QVBoxLayout(block);block_layout.setContentsMargins(12,10,12,12);block_layout.setSpacing(8)
            text=QLabel(label,block);text.setObjectName('settingsDetail');block_layout.addWidget(text)
            block_layout.addWidget(self._reference_segment(combo,choices));appearance_blocks.append(block)
            appearance_grid.addWidget(block,0,len(appearance_blocks)-1)
        for column in range(2):appearance_grid.setColumnStretch(column,1)
        al.addLayout(appearance_grid);self._appearance_grid=(appearance_grid,appearance_blocks)
        al.addWidget(_SettingsDivider(appearance))
        accent=QHBoxLayout();accent.setSpacing(8);accent.addWidget(QLabel('主题色',appearance),1)
        self.accent_color_button=_SettingsButton(appearance);self.accent_color_button.setObjectName('settingsColorButton')
        self.accent_color_button.setAccessibleName('自定义主题色');self.accent_color_button.setAutoDefault(False)
        self.accent_color_button.setToolTip('自定义主要操作与选中颜色；默认黑色在深色外观下自动反转以保持对比。')
        self.accent_color_button.setFixedHeight(28);self.accent_color_button.clicked.connect(self.choose_accent_color)
        accent.addWidget(self.accent_color_button)
        self.accent_reset_button=_SettingsButton('恢复默认',appearance);self.accent_reset_button.setObjectName('settingsReset')
        self.accent_reset_button.setAccessibleName('恢复默认黑色主题');self.accent_reset_button.setAutoDefault(False)
        self.accent_reset_button.setFixedHeight(28);self.accent_reset_button.clicked.connect(lambda:self._set_accent_color('#000000'))
        accent.addWidget(self.accent_reset_button);al.addLayout(accent)
        al.addWidget(_SettingsDivider(appearance))
        from accent_presets import AccentSwatch,PRESETS
        preset_row=QHBoxLayout();preset_row.setSpacing(8);preset_row.addWidget(QLabel('预设',appearance))
        self.accent_presets={}
        for name,color in PRESETS:
            swatch=AccentSwatch(name,color,appearance);swatch.clicked.connect(lambda _,color=color:self._set_accent_color(color))
            self.accent_presets[color]=swatch;preset_row.addWidget(swatch)
        preset_row.addStretch();al.addLayout(preset_row)
        self._accent_picker=None
        # Preserve the exact input objects and all original range/preview signals.
        dock=self.dock_card;dl=dock.layout();self._empty_layout(dl)
        self._empty_layout(self.interaction_card.layout());self.interaction_card.hide()
        dl.setContentsMargins(16,16,16,16);dl.setSpacing(16)
        section=QLabel('边缘停靠与触发',dock);section.setObjectName('settingsSection');dl.addWidget(section)
        dr=QGridLayout();dr.setHorizontalSpacing(12)
        trigger=self._reference_toggle(self.trigger_visible_checkbox,'启用触发区域',dock)
        empty=self._reference_toggle(self.keep_empty_handle_checkbox,'空搁架仍显示边缘入口',dock)
        # Each label and its switch form one bounded option, at both widths.
        for option in (trigger,empty):
            option.setObjectName('settingsToggleOption')
            option.layout().setContentsMargins(12,8,12,8)
        dr.addWidget(trigger,0,0);dr.addWidget(empty,0,1);dl.addLayout(dr)
        selectors=QGridLayout();selectors.setSpacing(12)
        selector_panels=[]
        for i,(label,control) in enumerate((('触发后显示',self.trigger_view_combo),)):
            panel=self._reference_subcard(dock);line=QHBoxLayout(panel);line.setContentsMargins(10,10,10,10);line.setSpacing(8)
            text=QLabel(label,panel);text.setObjectName('settingsDetail');line.addWidget(text,1)
            control.setMinimumSize(0,28);control.setMaximumHeight(28)
            if control is self.dock_color_button:control.setFixedWidth(108)
            else:control.setMaximumWidth(128)
            line.addWidget(control);selectors.addWidget(panel,0,i);selector_panels.append(panel)
        dl.addLayout(selectors)
        from display_triggers import DisplayTriggerEditor
        self.display_trigger_editor=DisplayTriggerEditor(self.store,dock)
        self.display_trigger_editor.profiles_changed.connect(self._emit_preview)
        self.display_trigger_editor.geometry_changed.connect(self._schedule_settings_fit)
        self.trigger_visible_checkbox.toggled.connect(self._update_trigger_demo)
        self.trigger_view_combo.currentIndexChanged.connect(self._update_trigger_demo)
        dl.addWidget(self.display_trigger_editor)
        from magnetic_editor import MagneticEditor
        self.magnetic_editor=MagneticEditor(self.store,dock)
        self.magnetic_editor.setObjectName('settingsInset')
        dl.addWidget(self.magnetic_editor)
        sensitivity_panel=self._reference_subcard(dock);sl=QHBoxLayout(sensitivity_panel);sl.setContentsMargins(12,12,12,12);sl.setSpacing(16)
        sl.addWidget(QLabel('摇动灵敏度 (1–100)',sensitivity_panel));sl.addWidget(self.shake_sensitivity_slider,1)
        self.shake_sensitivity_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons);self.shake_sensitivity_spin.setFixedSize(64,28)
        sl.addWidget(self.shake_sensitivity_spin);self.shake_sensitivity_reset_button.setFixedSize(28,28);sl.addWidget(self.shake_sensitivity_reset_button)
        dl.addWidget(sensitivity_panel);self.dock_position_hint.hide();self.shake_effort_label.hide();self.body_layout.addWidget(dock)
        kl=shortcuts.layout();self._empty_layout(kl);kl.setContentsMargins(18,16,18,16);kl.setSpacing(10)
        kl.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._pointer_paste_panel=shortcuts
        kh=QHBoxLayout();title=QLabel('全局快捷键',shortcuts);title.setToolTip('点击快捷键直接修改');title.setObjectName('settingsSection');kh.addWidget(title,1)
        reset=_SettingsButton('恢复默认',shortcuts);reset.setObjectName('settingsLink');reset.setAutoDefault(False)
        reset.clicked.connect(lambda:(self.shelf_shortcut_edit.setKeySequence(QKeySequence(SHELF_SHORTCUT)),self.overview_shortcut_edit.setKeySequence(QKeySequence(OVERVIEW_SHORTCUT))))
        kh.addWidget(reset);kl.addLayout(kh)
        for label,editor in (('打开小搁架',self.shelf_shortcut_edit),('打开内容总览',self.overview_shortcut_edit)):
            kl.addWidget(_SettingsDivider(shortcuts))
            row=QHBoxLayout();row.setSpacing(8);row.addWidget(QLabel(label,shortcuts),1)
            editor.setMinimumHeight(30);editor.setMaximumHeight(30);editor.setFixedWidth(175);row.addWidget(editor);kl.addLayout(row)
        self._empty_layout(startup.layout());startup.hide()
        kl.addWidget(_SettingsDivider(shortcuts))
        kl.addWidget(self._reference_toggle(self.startup_checkbox,'登录系统时自动启动',shortcuts))
        self.automatic_updates_checkbox=SettingsToggleSwitch('自动更新',shortcuts)
        self.automatic_updates_checkbox.setAccessibleName('自动检查并后台下载更新')
        self.automatic_updates_checkbox.setToolTip('后台下载更新，空闲时自动安装并重启；正在进行的传输完成后再更新。')
        self.automatic_updates_checkbox.toggled.connect(self._automatic_updates_changed)
        updates=self._card();ul=QVBoxLayout(updates);ul.setContentsMargins(16,16,16,16);ul.setSpacing(12)
        updates_title=QLabel('更新',updates);updates_title.setObjectName('settingsSection');ul.addWidget(updates_title)
        ul.addWidget(self._reference_toggle(self.automatic_updates_checkbox,'自动更新',updates))
        ul.addWidget(_SettingsDivider(updates))
        self.update_body_button=_SettingsButton('检查更新',updates)
        self.update_body_button.setObjectName('settingsBrowse');self.update_body_button.setAutoDefault(False)
        self.update_body_button.setAccessibleName('检查更新');self.update_body_button.clicked.connect(self.update_requested.emit)
        self.website_button=_SettingsButton('访问官网 ↗',updates)
        self.website_button.setObjectName('settingsBrowse')
        self.website_button.setAutoDefault(False)
        self.website_button.setAccessibleName('在浏览器打开 FlickDock 官网')
        self.website_button.clicked.connect(lambda:QDesktopServices.openUrl(QUrl('https://flickdock.cc.cd')))
        update_actions=QHBoxLayout();update_actions.setSpacing(8)
        update_actions.addWidget(self.update_body_button);update_actions.addWidget(self.website_button);update_actions.addStretch()
        self.export_diagnostics_button=_SettingsButton('导出诊断包',updates)
        self.export_diagnostics_button.setAutoDefault(False)
        self.export_diagnostics_button.clicked.connect(self.diagnostics_requested.emit)
        update_actions.insertWidget(2,self.export_diagnostics_button)
        ul.addLayout(update_actions)
        release=QLabel('FlickDock '+APP_VERSION,updates);release.setObjectName('settingsDetail');ul.addWidget(release)
        self.startup_status_label.setParent(shortcuts);self.startup_status_label.hide()
        self._pointer_paste_permission=None
        cl=cloud.layout();self._empty_layout(cl);cl.setContentsMargins(18,16,18,16);cl.setSpacing(8)
        cl.setAlignment(Qt.AlignmentFlag.AlignTop)
        ch=QLabel('云同步与存储',cloud);ch.setObjectName('settingsSection');cl.addWidget(ch)
        for idx,(control,label) in enumerate(((self.sync_upload_checkbox,'上传本机搁架到云端'),(self.sync_receive_checkbox,'接收云端与其他设备内容'),
                              (self.clipboard_sync_checkbox,'剪贴板同步（小于 20 MB）'),
                              (self.clipboard_success_checkbox,'剪贴板复制提示'),
                              (self.clipboard_history_checkbox,'剪贴板历史（仅本机）'))):
            if idx>0:cl.addWidget(_SettingsDivider(cloud))
            cl.addWidget(self._reference_toggle(control,label,cloud))
        cl.addWidget(_SettingsDivider(cloud))
        history_label=QLabel('历史存储位置',cloud)
        cl.addWidget(history_label)
        history_row=QHBoxLayout();history_row.setSpacing(8)
        self.history_folder_edit=SettingsLineEdit(cloud)
        self.history_folder_edit.setObjectName('settingsHistoryPath')
        self.history_folder_edit.setAccessibleName('剪贴板历史存储位置')
        self.history_folder_edit.setReadOnly(True)
        self.history_folder_edit.setFixedHeight(28)
        history_label.setBuddy(self.history_folder_edit)
        history_row.addWidget(self.history_folder_edit,1)
        self.history_browse=_SettingsButton('更改位置',cloud)
        self.history_browse.setObjectName('settingsBrowse');self.history_browse.setAutoDefault(False)
        self.history_browse.setAccessibleName('更改剪贴板历史存储位置')
        self.history_browse.setToolTip('现有记录和附件会随存储位置一起移动。')
        self.history_browse.clicked.connect(self.choose_history_directory)
        history_row.addWidget(self.history_browse);cl.addLayout(history_row)
        sl=storage.layout();self._empty_layout(sl);sl.setContentsMargins(16,16,16,16);sl.setSpacing(12)
        storage_title=QLabel('文件与保存',storage);storage_title.setObjectName('settingsSection');sl.addWidget(storage_title)
        sl.addWidget(self._reference_segment(self.capture_mode_combo,('快捷方式','复制到保存位置')))
        path=QHBoxLayout();path.setSpacing(8);self.folder_edit.setMinimumHeight(28);self.folder_edit.setMaximumHeight(28);path.addWidget(self.folder_edit,1)
        browse=_SettingsButton('浏览…',storage);browse.setMinimumHeight(28);browse.setObjectName('settingsBrowse');browse.setAutoDefault(False);browse.clicked.connect(self.choose_directory);path.addWidget(browse);sl.addLayout(path)
        video=self._card();vl=QVBoxLayout(video);vl.setContentsMargins(16,16,16,16);vl.setSpacing(12)
        video_heading=QLabel('视频解析',video);video_heading.setObjectName('settingsSection');vl.addWidget(video_heading)
        vl.addWidget(self._reference_toggle(self.video_prompt_checkbox,'复制视频链接时提示解析',video))
        video_note=QLabel('视频保存位置可在总览的「视频解析」中更改。',video);video_note.setObjectName('settingsDetail');video_note.setWordWrap(True);vl.addWidget(video_note)
        translation=self._card();tl=QVBoxLayout(translation);tl.setContentsMargins(16,16,16,16);tl.setSpacing(12)
        title=QLabel('翻译',translation);title.setObjectName('settingsSection');tl.addWidget(title)
        self.translation_switch=SettingsToggleSwitch('复制文字时提示翻译',translation)
        self.translation_switch.setChecked(self.store.translation_enabled)
        tl.addWidget(self._reference_toggle(self.translation_switch,'复制文字时提示翻译',translation))
        tl.addWidget(_SettingsDivider(translation))
        target_row=QHBoxLayout();target_row.addWidget(QLabel('目标语言',translation),1)
        self.translation_language=SettingsComboBox(translation)
        self.translation_language.setAccessibleName('翻译目标语言')
        from translation_languages import LANGUAGES
        for code,label,_ in LANGUAGES:self.translation_language.addItem(label,code)
        self.translation_language.setCurrentIndex(self.translation_language.findData(self.store.translation_target))
        target_row.addWidget(self.translation_language);tl.addLayout(target_row)
        self.translation_switch.toggled.connect(lambda enabled:self._translation_preference(translation_enabled=enabled))
        self.translation_language.currentIndexChanged.connect(lambda _:self._translation_preference(translation_target=self.translation_language.currentData()))
        self.store.changed.connect(self._refresh_translation_preferences)
        about=self._card()
        self.footer_frame=about
        about_layout=QVBoxLayout(about);about_layout.setContentsMargins(16,16,16,16);about_layout.setSpacing(8)
        about_title=QLabel('关于与第三方许可',about);about_title.setObjectName('settingsSection');about_layout.addWidget(about_title)
        about_row=QHBoxLayout()
        self.author_button.setMinimumHeight(28);about_row.addWidget(self.author_button)
        self.reference_about_button=_SettingsButton("关于与第三方许可",about);self.reference_about_button.setObjectName("settingsLink")
        self.reference_about_button.clicked.connect(self.show_licenses);about_row.addWidget(self.reference_about_button);about_row.addStretch()
        about.layout().addLayout(about_row)
        self.setting_categories=(('常规',(shortcuts,)),('账号与设备',(self.account_slot,)),('外观与交互',(appearance,dock)),('同步与剪贴板',(cloud,)),('文件与保存',(storage,)),('视频解析',(video,)),('翻译',(translation,)),('更新',(updates,)),('关于与许可',(about,)))
        for section,description in (
            (shortcuts,'点击快捷键输入框，再按下你想使用的组合键。'),
            (appearance,'主题外观和主题色会立即预览。默认总览布局用于打开内容总览时。'),
            (dock,'打开边缘入口需要触发区域已启用；文件磁吸只在拖动文件时响应。'),
            (cloud,'上传和接收可分别关闭；剪贴板历史仅保存在本机。'),
            (storage,'快捷方式引用原文件；复制模式会保留一份独立副本，再移动原文件也不影响副本。'),
            (translation,'复制文字后可以从提示中翻译。输入时自动翻译可在翻译器中开启。'),
            (updates,'自动更新会等待传输结束；诊断包可用于排查启动、更新和传输问题。'),
            (about,'查看 FlickDock 版本、作者信息和随程序分发的第三方许可。'),
        ):
            note=QLabel(description,section);note.setObjectName('settingsDetail');note.setWordWrap(True)
            section.layout().insertWidget(1,note)
        for control,description in (
            (self.startup_checkbox,'登录操作系统后自动启动 FlickDock。'),
            (self.trigger_visible_checkbox,'统一开启或停用各显示器的边缘触发。'),
            (self.keep_empty_handle_checkbox,'搁架没有内容时，也在已启用的边缘保留入口。'),
            (self.trigger_view_combo,'选择触发边缘入口时显示小搁架或内容总览。'),
            (self.shake_sensitivity_slider,'向右调高后，小幅摇动也更容易触发。'),
            (self.shake_sensitivity_spin,'向右调高后，小幅摇动也更容易触发。'),
            (self.sync_upload_checkbox,'将本机搁架内容上传到已登录的账号。'),
            (self.sync_receive_checkbox,'接收同账号在其他设备上写入云端的内容。'),
            (self.clipboard_sync_checkbox,'在同账号设备间同步受支持的剪贴板内容。'),
            (self.clipboard_success_checkbox,'复制到剪贴板时显示成功提示。'),
            (self.folder_edit,'选择「复制到保存位置」时，搁架文件会保存到此目录。'),
            (self.update_body_button,'立即查看是否有可用的新版本。'),
            (self.export_diagnostics_button,'导出本机日志和诊断信息，用于排查问题。'),
            (self.clipboard_history_checkbox,'把剪贴板记录保存在本机，供日后查找。'),
            (self.video_prompt_checkbox,'复制受支持的视频链接时给出解析入口。'),
            (self.translation_switch,'复制文字时显示翻译提示。'),
            (self.translation_language,'为复制翻译提示选择默认的译文语言。'),
        ):
            control.setToolTip(description);control.setAccessibleDescription(description)
        for label,sections in self.setting_categories:
            self.category_list.addItem(label)
            for section in sections:
                self.body_layout.removeWidget(section)
                if section.parentWidget() is not self.body:
                    section.setParent(self.body)
                self.body_layout.addItem(_MeasuredSettingsItem(section))
        self.body_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.body_layout.setSizeConstraints(QLayout.SizeConstraint.SetMinimumSize,QLayout.SizeConstraint.SetNoConstraint)
        self._body_fit_timer=QTimer(self);self._body_fit_timer.setSingleShot(True)
        self._body_fit_timer.timeout.connect(self._fit_settings_top)
        self._settings_adaptive=(dr,trigger,empty,selectors,selector_panels)
        self.body.installEventFilter(self)
        self.scroll.viewport().installEventFilter(self)
        root.addWidget(self.error_label)
        root.addWidget(self.update_error_label)
        self._show_layout(root);self._show_layout(self.body_layout)
        self._update_trigger_demo()
        self.display_trigger_editor.load_values()
        self.update_activity.setVisible(self.update_activity.active)
        self.update_notes_area.hide()
        from settings_navigation import SettingsNavigation
        self._anchor_navigation=SettingsNavigation(self)
        self.category_list.currentRowChanged.connect(self._select_category)
        self.category_list.itemClicked.connect(lambda item:self._select_category(self.category_list.row(item)))
        self.category_list.setCurrentRow(0)

    def _update_trigger_demo(self,*_):
        self.display_trigger_editor.set_demo_options(
            self.trigger_visible_checkbox.isChecked(),self.trigger_view_combo.currentData())

    def _select_category(self,index):
        self._anchor_navigation.go(index)

    def _translation_preference(self,**values):
        self._queue_preferences(**values)

    def _refresh_translation_preferences(self):
        if getattr(self,'_preference_writer',None) and self._preference_writer.busy:return
        from PySide6.QtCore import QSignalBlocker
        with QSignalBlocker(self.translation_switch),QSignalBlocker(self.translation_language):
            self.translation_switch.setChecked(self.store.translation_enabled)
            self.translation_language.setCurrentIndex(self.translation_language.findData(self.store.translation_target))

    def select_category(self,label,*,animate=True):
        index=next(index for index,(title,_) in enumerate(self.setting_categories) if title==label)
        self._anchor_navigation.go(index,animate=animate)

    @property
    def update_state(self):
        return self._update_state

    def set_account_panel(self, widget):
        """Place a caller-owned account view first, without importing its module."""
        previous = self._account_panel
        if previous is widget:
            return previous
        if previous is not None:
            if hasattr(previous,'height_changed'):previous.height_changed.disconnect(self._fit_settings_top)
            self.account_slot_layout.removeWidget(previous)
            previous.hide()
            previous.setParent(None)
        self._account_panel = widget
        if widget is not None:
            self.account_slot_layout.addWidget(widget)
            self.account_placeholder.hide()
            widget.show()
            for child in [widget, *widget.findChildren(QWidget)]:
                child.installEventFilter(self)
            if hasattr(widget, "apply_theme"):
                widget.apply_theme(self.theme_combo.currentData())
            if hasattr(widget,'height_changed'):widget.height_changed.connect(self._fit_settings_top)
        else:
            self.account_placeholder.show()
        QTimer.singleShot(0,self._fit_settings_top)
        return previous

    def set_pointer_paste_permission(self,required,authorize,*,unified=False,listener_pending=False):
        if self._pointer_paste_permission is None:
            panel=QWidget(self._pointer_paste_panel);layout=QVBoxLayout(panel);layout.setContentsMargins(0,0,0,0);layout.setSpacing(6)
            label=QLabel('集中检查剪贴板、跨应用粘贴和本地网络授权。' if unified else '跨应用粘贴需要允许 FlickDock 使用 macOS 辅助功能。',panel);label.setWordWrap(True);layout.addWidget(label)
            self._pointer_paste_label=label
            button=_SettingsButton('Mac 权限设置' if unified else '前往授权',panel);button.setAutoDefault(False);button.clicked.connect(authorize);layout.addWidget(button)
            self._pointer_paste_panel.layout().addWidget(panel);self._pointer_paste_permission=panel
        self._pointer_paste_permission.setVisible(bool(required or unified))
        if unified:self._pointer_paste_label.setText('部分 Mac 权限尚未允许或无法检测，请集中检查并设置。' if required else
            '权限已允许，跨应用粘贴监听待恢复。请重新检测。' if listener_pending else '集中检查剪贴板、跨应用粘贴和本地网络授权。')

    def set_update_state(self, state, version="", received=0, total=0, error="",**details):
        """Render update feedback beside the single explicit update action."""
        received, total = max(0, int(received)), max(0, int(total))
        labels = {
            "idle": ("", "检查更新"), "checking": ("正在检查…", "检查中…"),
            "latest": ("已是最新版本", "检查更新"),
            "available": ("有新版本", "立即更新"),
            "connecting":("正在连接下载服务器…","连接中…"),
            "reconnecting":("正在重新连接…","重新连接中…"),
            "paused":("下载已暂停","继续下载"),
            "downloading": (f"正在下载 {min(100, round(received*100/total))}%" if total else "正在下载…", "更新中…"),
            "verifying": ("正在校验…", "更新中…"), "ready": ("更新已准备好", "重启并安装"),
            "installing": ("正在安装…", "更新中…"), "handoff": ("请将 FlickDock 拖到“应用程序”", "检查更新"),
            "cancelling": ("正在取消…", "更新中…"),
            "cancelled": ("更新已取消", "继续更新" if version else "检查更新"),
            "error": ("更新失败" if version else "检查失败", "重试更新" if version else "重试检查"),
        }
        if state not in labels:
            raise ValueError(f"Unknown update state: {state}")
        self._update_state = state
        status, action = labels[state]
        offered=bool(version) and state in ('available','ready','cancelled','error')
        self.update_version_label.setText('v'+str(version) if offered else '')
        self.update_version_label.setVisible(offered)
        buttons=(self.update_button,self.update_body_button)
        for button in buttons:
            button.setProperty('updateAvailable',offered)
            button.style().unpolish(button);button.style().polish(button)
        self.update_status_label.setText(status)
        self.update_status_label.setAccessibleName(status + (f"，版本 {version}" if version else ""))
        self.update_status_label.setAccessibleDescription(str(error))
        self.update_status_label.setToolTip(str(error))
        if hasattr(self,'update_error_label'):
            self.update_error_label.setText(str(error)[:800] if state=='error' else '')
            self.update_error_label.setVisible(state=='error' and bool(error))
        for button in buttons:button.setText(action);button.setAccessibleName(action)
        busy=state in ('checking','connecting','reconnecting','downloading','verifying','installing','cancelling')
        if busy and any(button.hasFocus() for button in buttons):
            # Disabling the focused button makes QDialog advance to Close with
            # TabFocusReason, which paints a misleading keyboard focus ring.
            self.title_bar.setFocus(Qt.FocusReason.OtherFocusReason)
        restore_focus=not busy and self.title_bar.hasFocus()
        for button in buttons:button.setEnabled(not busy)
        if restore_focus:self.update_button.setFocus(Qt.FocusReason.OtherFocusReason)
        self.update_activity.set_activity(state, received, total)
        if not self.update_activity.active and self.isVisible():
            self.surface.layout().activate()
            self.surface.repaint();self.repaint()

    def set_update_details(self,version,notes):
        self.update_notes_label.clear()
        self.update_notes_area.hide()

    def paintEvent(self,event):
        from surface_morph import paint_surface_shadow
        painter=QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(event.rect(),Qt.GlobalColor.transparent)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        paint_surface_shadow(painter,QRectF(self.surface.geometry()),self._shadow_cache,
            radius=RADIUS_WINDOW_PX,blur=28,offset=QPointF(0,4),color=QColor(0,0,0,40))
        painter.end()

    def set_lan_panel(self, widget):
        """Mount the local transfer view directly after the account card."""
        previous = self._lan_panel
        if previous is widget:
            return previous
        if previous is not None:
            self.body_layout.removeWidget(previous)
            previous.hide()
            previous.setParent(None)
        self._lan_panel = widget
        if widget is not None:
            self.body_layout.insertWidget(self.body_layout.indexOf(self.account_slot)+1, widget)
            widget.show()
            for child in [widget, *widget.findChildren(QWidget)]:
                child.installEventFilter(self)
            if hasattr(widget, "apply_theme"):
                widget.apply_theme(self.theme_combo.currentData())
        return previous

    def eventFilter(self, watched, event):
        if event.type() not in (QEvent.Type.Enter,QEvent.Type.Leave,QEvent.Type.MouseButtonPress,
                                QEvent.Type.MouseButtonRelease,QEvent.Type.KeyPress,QEvent.Type.Resize,QEvent.Type.LayoutRequest):
            return False
        if isinstance(watched,QPushButton) and watched.objectName()=='settingsSegmentButton' and event.type() in (QEvent.Type.Enter,QEvent.Type.Leave):
            watched.setProperty('segmentHover',event.type()==QEvent.Type.Enter)
            watched.style().unpolish(watched);watched.style().polish(watched);watched.update()
        if watched is getattr(self,'version_label',None):
            if event.type()==QEvent.Type.MouseButtonPress and event.button()==Qt.MouseButton.LeftButton:return True
            if ((event.type()==QEvent.Type.MouseButtonRelease and event.button()==Qt.MouseButton.LeftButton)
                    or event.type()==QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Return,Qt.Key.Key_Space)):
                self.show_release_history();return True
        if watched is getattr(self,'_reference_top',None) and event.type()==QEvent.Type.Resize:
            # CSS grid's 8/4 spans include the seven/three internal 16px gaps.
            # Qt drops those empty-track gaps, so explicitly retain the same
            # column widths rather than approximating them with a 2:1 layout.
            self._adapt_settings_layout()
        if (watched is getattr(self,'body',None) and event.type()==QEvent.Type.LayoutRequest
                or watched is getattr(getattr(self,'scroll',None),'viewport',lambda:None)() and event.type()==QEvent.Type.Resize):
            self._schedule_settings_fit()
        if (watched is getattr(self,'body',None) or watched is getattr(getattr(self,'scroll',None),'viewport',lambda:None)()) and event.type()==QEvent.Type.Resize:
            self._adapt_settings_layout()
        # QKeySequenceEdit consumes Esc while recording a shortcut. Closing
        # settings consistently must still use the dialog's reject path.
        if (event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape
                and isinstance(watched, QWidget) and watched.window() is self):
            self.reject()
            event.accept()
            return True
        return super().eventFilter(watched, event)

    def show_release_history(self):
        from release_history import history_text
        dialog=getattr(self,'_release_history_dialog',None)
        if dialog is None:
            dialog=ReferenceModalDialog(self,surface_width=500,modal=True)
            dialog.setWindowTitle('FlickDock 更新记录');self._release_history_dialog=dialog
            header=QHBoxLayout();header.addWidget(QLabel('版本更新记录',dialog.body),1)
            close=SettingsCloseButton(dialog.body);close.clicked.connect(dialog.reject);header.addWidget(close)
            dialog.body_layout.addLayout(header)
            label=QLabel(history_text(),dialog.body);label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText);label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            dialog.body_layout.addWidget(label)
        theme=self.theme_combo.currentData();dialog.set_surface_theme(theme)
        ink='#F5F5F7' if theme=='dark' else '#1D1D1F'
        dialog.setStyleSheet(f'QLabel{{color:{ink};background:transparent;font-size:11px;}}')
        dialog.show();dialog.raise_()

    def _adapt_settings_layout(self):
        if not hasattr(self,'_settings_adaptive'):return
        # A previous fixed child must not dictate the next breakpoint. The
        # viewport is the available space; the body may still have its old hint.
        width=self.scroll.viewport().width()-36
        if getattr(self,'_settings_layout_width',None)==width:return
        self._settings_layout_width=width
        narrow=width<540
        dr,trigger,empty,selectors,panels=self._settings_adaptive
        dr.removeWidget(empty);dr.addWidget(empty,1 if narrow else 0,0 if narrow else 1)
        for i,panel in enumerate(panels):
            selectors.removeWidget(panel);selectors.addWidget(panel,i if narrow else 0,0 if narrow else i)
        grid,blocks=self._appearance_grid
        for index,block in enumerate(blocks):
            grid.removeWidget(block);grid.addWidget(block,index if narrow else 0,0 if narrow else index)
        grid.setColumnStretch(1,0 if narrow else 1)
        self._fit_settings_top()

    def _fit_settings_body(self):
        # Measure sections explicitly: Qt's nested HFW totalSizeHint uses an
        # ideal width and can compress an accordion or preserve a stale tail.
        # These are scroll-content heights, never native window dimensions.
        layout=self.body_layout;margins=layout.contentsMargins();heights=[]
        for index in range(layout.count()):
            section=layout.itemAt(index).widget()
            if section is None or section.isHidden():continue
            inner=section.layout()
            wrapped=inner.totalHeightForWidth(section.width()) if inner is not None and inner.hasHeightForWidth() else -1
            if section is self.account_slot and self._account_panel is not None:
                height=self._account_panel.heightForWidth(max(1,section.width()))
            else:height=max(section.sizeHint().height(),section.minimumSizeHint().height(),wrapped)
            if section.minimumHeight()!=height or section.maximumHeight()!=height:section.setFixedHeight(height)
            heights.append(height)
        height=margins.top()+margins.bottom()+sum(heights)+max(0,len(heights)-1)*layout.spacing()
        height=max(height,self.scroll.viewport().height())
        if self.body.minimumHeight()!=height or self.body.maximumHeight()!=height:self.body.setFixedHeight(height)

    def _schedule_settings_fit(self):
        # A single queued fit replaces repeated synchronous whole-document
        # measurements when a group of children changes in one frame.
        if hasattr(self,'_body_fit_timer'):self._body_fit_timer.start(0)

    def _fit_settings_top(self):
        if not hasattr(self,'_reference_top'):return
        self.body_layout.activate();self._fit_settings_body()

    def _card(self):
        card = _SettingsCard(self)
        card.setObjectName("settingsCard")
        return card

    @staticmethod
    def _number_field(minimum, maximum, suffix, parent):
        field = SettingsSpinBox(parent)
        field.setRange(minimum, maximum)
        field.setSuffix(suffix)
        field.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.UpDownArrows)
        field.setAlignment(Qt.AlignmentFlag.AlignCenter)
        field.setMinimumHeight(34)
        field.setFixedWidth(104)
        return field

    def _dock_card(self):
        card = _MeasuredSettingsFrame(self);card.setObjectName("settingsCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        dock_heading = QLabel("边缘停靠", card)
        dock_heading.setObjectName("settingsSection")
        layout.addWidget(dock_heading)
        self.trigger_visible_checkbox = SettingsToggleSwitch("启用触发区域", card)
        self.trigger_visible_checkbox.setAccessibleName("启用触发区域")
        layout.addWidget(self.trigger_visible_checkbox)
        edge_row = QHBoxLayout()
        edge_row.addWidget(QLabel("停靠边缘", card), 1)
        self.dock_edge_combo = SettingsComboBox(card)
        for label, value in (("右侧", "right"), ("左侧", "left"), ("顶部", "top"), ("底部", "bottom")):
            self.dock_edge_combo.addItem(label, value)
        self.dock_edge_combo.setMinimumWidth(160)
        self.dock_edge_combo.setAccessibleName("停靠边缘")
        edge_row.addWidget(self.dock_edge_combo)
        layout.addLayout(edge_row)
        position_row = QHBoxLayout()
        position_row.setSpacing(12)
        position_row.addWidget(QLabel("边缘位置", card))
        self.dock_position_slider = SettingsSlider(Qt.Orientation.Horizontal, card)
        self.dock_position_slider.setRange(0, 100)
        self.dock_position_slider.setAccessibleName("边缘位置")
        position_row.addWidget(self.dock_position_slider, 1)
        self.dock_position_spin = self._number_field(0, 100, " %", card)
        self.dock_position_spin.setAccessibleName("边缘位置百分比")
        position_row.addWidget(self.dock_position_spin)
        self.dock_position_slider.valueChanged.connect(self.dock_position_spin.setValue)
        self.dock_position_spin.valueChanged.connect(self.dock_position_slider.setValue)
        layout.addLayout(position_row)
        self.dock_position_hint = QLabel(card)
        self.dock_position_hint.setObjectName("settingsDetail")
        self.dock_position_hint.setWordWrap(True)
        layout.addWidget(self.dock_position_hint)
        for name, label in (("dock_length", "触发区长度"), ("dock_thickness", "触发区厚度")):
            row = QHBoxLayout()
            row.addWidget(QLabel(label, card), 1)
            field = self._number_field(*DOCK_RANGES[name], " px", card)
            field.setAccessibleName(label)
            setattr(self, name + "_spin", field)
            row.addWidget(field)
            layout.addLayout(row)
        color_row = QHBoxLayout()
        color_row.addWidget(QLabel("标记颜色", card), 1)
        self.dock_color_button = _SettingsButton(card)
        self.dock_color_button.setMinimumSize(130, 36)
        self.dock_color_button.setAccessibleName("触发区域标记颜色")
        self.dock_color_button.clicked.connect(self.choose_dock_color)
        color_row.addWidget(self.dock_color_button)
        layout.addLayout(color_row)
        opacity_row = QHBoxLayout()
        opacity_row.setSpacing(12)
        opacity_row.addWidget(QLabel("不透明度", card))
        self.dock_opacity_slider = SettingsSlider(Qt.Orientation.Horizontal, card)
        self.dock_opacity_slider.setRange(0, 100)
        self.dock_opacity_slider.setAccessibleName("触发区域不透明度")
        opacity_row.addWidget(self.dock_opacity_slider, 1)
        self.dock_opacity_spin = self._number_field(0, 100, " %", card)
        self.dock_opacity_spin.setAccessibleName("不透明度百分比")
        opacity_row.addWidget(self.dock_opacity_spin)
        self.dock_opacity_slider.valueChanged.connect(self.dock_opacity_spin.setValue)
        self.dock_opacity_spin.valueChanged.connect(self.dock_opacity_slider.setValue)
        layout.addLayout(opacity_row)
        self.dock_edge_combo.currentIndexChanged.connect(self._update_dock_hint)
        self.dock_edge_combo.currentIndexChanged.connect(self._emit_preview)
        for control in (self.dock_position_spin, self.dock_length_spin, self.dock_thickness_spin, self.dock_opacity_spin):
            control.valueChanged.connect(self._emit_preview)
        self.trigger_visible_checkbox.toggled.connect(self._emit_preview)
        self._update_dock_hint()
        return card

    def _interaction_card(self):
        card = self._card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        interaction_heading = QLabel("触发与摇动", card)
        interaction_heading.setObjectName("settingsSection")
        layout.addWidget(interaction_heading)
        self.keep_empty_handle_checkbox = SettingsToggleSwitch("空搁架仍显示边缘入口", card)
        self.keep_empty_handle_checkbox.setAccessibleName("空搁架仍显示边缘入口")
        layout.addWidget(self.keep_empty_handle_checkbox)
        row = QHBoxLayout()
        row.addWidget(QLabel("触发后显示", card), 1)
        self.trigger_view_combo = SettingsComboBox(card)
        self.trigger_view_combo.addItem("小搁架", "compact")
        self.trigger_view_combo.addItem("内容总览", "expanded")
        self.trigger_view_combo.setMinimumWidth(190)
        self.trigger_view_combo.setAccessibleName("触发后显示的视图")
        row.addWidget(self.trigger_view_combo)
        layout.addLayout(row)
        sensitivity = QHBoxLayout()
        sensitivity.setSpacing(10)
        sensitivity.addWidget(QLabel("摇动灵敏度", card))
        self.shake_sensitivity_slider = SettingsSlider(Qt.Orientation.Horizontal, card)
        self.shake_sensitivity_slider.setRange(1, 100)
        self.shake_sensitivity_slider.setAccessibleName("摇动灵敏度")
        sensitivity.addWidget(self.shake_sensitivity_slider, 1)
        self.shake_sensitivity_spin = self._number_field(1, 100, "", card)
        self.shake_sensitivity_spin.setAccessibleName("摇动灵敏度数值")
        self.shake_sensitivity_spin.setFixedWidth(76)
        sensitivity.addWidget(self.shake_sensitivity_spin)
        self.shake_sensitivity_reset_button = SettingsResetButton(card)
        self.shake_sensitivity_reset_button.clicked.connect(lambda: self.shake_sensitivity_spin.setValue(DEFAULT_SHAKE_SENSITIVITY))
        sensitivity.addWidget(self.shake_sensitivity_reset_button)
        self.shake_sensitivity_slider.valueChanged.connect(self.shake_sensitivity_spin.setValue)
        self.shake_sensitivity_spin.valueChanged.connect(self.shake_sensitivity_slider.setValue)
        self.shake_sensitivity_spin.valueChanged.connect(self._emit_gesture_preview)
        layout.addLayout(sensitivity)
        self.shake_effort_label=QLabel(card)
        self.shake_effort_label.setObjectName('settingsDetail')
        layout.addWidget(self.shake_effort_label)
        return card

    def _update_dock_hint(self):
        vertical = self.dock_edge_combo.currentData() in ("left", "right")
        self.dock_position_hint.setText("0% 靠上，100% 靠下。" if vertical else "0% 靠左，100% 靠右。")

    def _dock_values(self):
        return {"dock_edge": self.dock_edge_combo.currentData(), "dock_position": self.dock_position_spin.value(),
                "dock_length": self.dock_length_spin.value(), "dock_thickness": self.dock_thickness_spin.value(),
                "trigger_visible": self.trigger_visible_checkbox.isChecked(), "dock_color": self._draft_color,
                "dock_opacity": self.dock_opacity_spin.value(),
                "display_triggers": self.display_trigger_editor.profiles()}

    def _emit_preview(self, *_):
        if not self._loading_values and self.isVisible():
            self._preview_active = True
            self.preview_changed.emit(self._dock_values())

    def _emit_gesture_preview(self,*_):
        from shake_detector import config_for_sensitivity
        value=self.shake_sensitivity_spin.value()
        config=config_for_sensitivity(value)
        effort='更用力' if value<36 else '适中力度' if value<80 else '更轻快'
        self.shake_effort_label.setText(f'{effort} · {config.reversals} 次有效换向')
        if not self._loading_values and self.isVisible():
            self.gesture_preview_changed.emit(value)

    def _finish_preview(self, force=False):
        if self._preview_active or force:
            self._preview_active = False
            self.preview_changed.emit(None)
            self.gesture_preview_changed.emit(None)

    def _set_dock_color(self, value):
        color = QColor(value)
        if not color.isValid():
            return
        self._draft_color = color.name()
        self.dock_color_button.setText(self._draft_color.upper())
        ratio = max(1.0, self.devicePixelRatioF())
        swatch = QPixmap(round(18 * ratio), round(18 * ratio))
        swatch.setDevicePixelRatio(ratio)
        swatch.fill(Qt.GlobalColor.transparent)
        painter = QPainter(swatch)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#8793a3"), .7))
        painter.setBrush(color)
        painter.drawEllipse(1, 1, 16, 16)
        painter.end()
        self.dock_color_button.setIcon(QIcon(swatch))
        self._emit_preview()

    def choose_dock_color(self):
        original = self._draft_color
        picker = QColorDialog(QColor(original), self)
        picker.setWindowTitle("触发区域标记颜色")
        picker.setOption(QColorDialog.ColorDialogOption.DontUseNativeDialog, True)
        from native_ui_common import style_color_dialog
        style_color_dialog(picker,self.theme_combo.currentData())
        picker.currentColorChanged.connect(lambda color: self._set_dock_color(color) if color.isValid() else None)
        if picker.exec() != QDialog.DialogCode.Accepted:
            self._set_dock_color(original)
        else:self._queue_dock_preferences()
        picker.deleteLater()

    def _set_accent_color(self,value):
        from theme_accent import normalize
        self._draft_accent=normalize(value.name() if isinstance(value,QColor) else value)
        self.accent_color_button.setText(self._draft_accent)
        swatch=QPixmap(18,18);swatch.fill(Qt.transparent)
        painter=QPainter(swatch);painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(QColor(self._draft_accent));painter.setPen(QPen(QColor('#A3A3A3'),1))
        painter.drawRoundedRect(QRectF(2.5,2.5,13,13),3,3);painter.end()
        self.accent_color_button.setIcon(QIcon(swatch))
        for color,button in getattr(self,'accent_presets',{}).items():button.setChecked(color.upper()==self._draft_accent)
        self._queue_preferences(accent_color=self._draft_accent)

    def choose_accent_color(self):
        from qt_lifetime import guard
        if self._accent_picker is not None:
            self._accent_picker.raise_();self._accent_picker.activateWindow();return
        picker=QColorDialog(QColor(self._draft_accent),self);self._accent_picker=picker
        picker.setWindowTitle('自定义主题色');picker.setOption(QColorDialog.DontUseNativeDialog,True)
        from native_ui_common import style_color_dialog
        style_color_dialog(picker,self.theme_combo.currentData())
        picker.setAttribute(Qt.WA_DeleteOnClose)
        picker.accepted.connect(guard(self,lambda dialog,selection:dialog._set_accent_color(selection.currentColor()),picker))
        picker.finished.connect(guard(self,lambda dialog,result:setattr(dialog,'_accent_picker',None)))
        picker.open()

    def show_author(self):
        if self.author_dialog is None:
            self.author_dialog = AuthorDialog(self, self.theme_combo.currentData())
        self.author_dialog.apply_theme(self.theme_combo.currentData())
        self.author_dialog.show()
        self.author_dialog.raise_()
        self.author_dialog.activateWindow()

    def show_licenses(self):
        self.show_author()
        self.license_dialog = self.author_dialog.show_licenses()

    def load_values(self):
        self._loading_values = True
        self.display_trigger_editor.load_values()
        self.magnetic_editor.load_values()
        self.automatic_updates_checkbox.setChecked(self.store.automatic_updates)
        self.sync_upload_checkbox.setChecked(self.store.sync_upload_enabled)
        self.sync_receive_checkbox.setChecked(self.store.sync_receive_enabled)
        self.clipboard_sync_checkbox.setChecked(self.store.clipboard_sync_enabled)
        self.video_prompt_checkbox.setChecked(self.store.video_link_prompt)
        self.clipboard_success_checkbox.setChecked(self.store.clipboard_success_notice)
        self.clipboard_history_checkbox.setChecked(self.store.clipboard_history_enabled)
        self.history_folder_edit.setText(self.store.clipboard_history_dir)
        writer=getattr(self,'_preference_writer',None)
        theme=self._applied_settings_theme if writer is not None and writer.busy else self.store.theme
        self.theme_combo.setCurrentIndex(1 if theme=="dark" else 0)
        self._set_accent_color(self.store.accent_color)
        self.folder_edit.setText(str(self.store.capture_dir))
        self.capture_mode_combo.setCurrentIndex(self.capture_mode_combo.findData(self.store.capture_mode))
        self.keep_empty_handle_checkbox.setChecked(self.store.keep_empty_handle)
        self.trigger_view_combo.setCurrentIndex(self.trigger_view_combo.findData(self.store.trigger_view))
        self.shake_sensitivity_spin.setValue(self.store.shake_sensitivity)
        self.startup_checkbox.setChecked(self.store.autostart)
        startup = self.store.startup_status()
        self.startup_status_label.hide()
        self.startup_status_label.setText(
            "已启用登录启动" if startup.enabled else startup.reason if self.store.autostart else "已关闭登录启动")
        self.startup_checkbox.setToolTip(self.startup_status_label.text())
        self.view_combo.setCurrentIndex(1 if self.store.view_mode == "icons" else 0)
        self.dock_edge_combo.setCurrentIndex(self.dock_edge_combo.findData(self.store.dock_edge))
        self.dock_position_spin.setValue(self.store.dock_position)
        self.dock_length_spin.setValue(self.store.dock_length)
        self.dock_thickness_spin.setValue(self.store.dock_thickness)
        self.trigger_visible_checkbox.setChecked(self.store.trigger_visible)
        self.dock_opacity_spin.setValue(self.store.dock_opacity)
        self._set_dock_color(self.store.dock_color)
        self.shelf_shortcut_edit.setKeySequence(QKeySequence(self.store.shelf_shortcut))
        self.overview_shortcut_edit.setKeySequence(QKeySequence(self.store.overview_shortcut))
        self.error_label.clear()
        self.error_label.hide()
        self.apply_theme(theme)
        self._loading_values = False
        self._emit_preview()
        self._emit_gesture_preview()

    def _sync_direction_changed(self, _checked):
        self._queue_preferences(sync_upload_enabled=self.sync_upload_checkbox.isChecked(),
                                sync_receive_enabled=self.sync_receive_checkbox.isChecked())

    def _automatic_updates_changed(self,checked):
        self._queue_preferences(automatic_updates=checked)

    def _clipboard_success_changed(self,checked):
        self._queue_preferences(clipboard_success_notice=checked)

    def _clipboard_history_changed(self,checked):
        self._queue_preferences(clipboard_history_enabled=checked)

    def _clipboard_sync_changed(self,checked):
        self._queue_preferences(clipboard_sync_enabled=checked,clipboard_notice_seen=True)

    def _video_prompt_changed(self,checked):
        self._queue_preferences(video_link_prompt=checked)

    def _sync_direction_controls(self):
        if getattr(self,'_preference_writer',None) and self._preference_writer.busy:return
        for control, value in ((self.sync_upload_checkbox, self.store.sync_upload_enabled),
                               (self.video_prompt_checkbox,self.store.video_link_prompt),
                               (self.sync_receive_checkbox, self.store.sync_receive_enabled)):
            blocked = control.blockSignals(True)
            control.setChecked(value)
            control.blockSignals(blocked)

    def showEvent(self, event):
        self.load_values()
        super().showEvent(event)
        remove_host_window_shadow(self)
        if not self._preview_active:
            self._emit_preview()

    def changeEvent(self,event):
        super().changeEvent(event)
        if event.type()==QEvent.WindowStateChange and self.isMinimized():
            self._commit_pending_theme()
            self._finish_preview()

    def done(self, result):
        self._commit_pending_theme()
        self._preference_writer.flush()
        if self._window_fade.defer_done(result,self.done):return
        self._finish_preview(force=True)
        super().done(result)

    def hideEvent(self, event):
        self._commit_pending_theme()
        self._finish_preview()
        super().hideEvent(event)

    def choose_history_directory(self):
        chosen=QFileDialog.getExistingDirectory(self,'选择剪贴板历史存储位置',self.store.clipboard_history_dir)
        if not chosen or Path(chosen)==Path(self.store.clipboard_history_dir):return
        self.history_browse.setEnabled(False)
        self.history_browse.setText('正在迁移…')
        self._queue_preferences(clipboard_history_dir=chosen)

    def choose_directory(self):
        chosen = QFileDialog.getExistingDirectory(self, "选择内容保存位置", self.folder_edit.text() or str(self.store.capture_dir))
        if chosen:
            self.folder_edit.setText(chosen)
            self._queue_preferences(capture_dir=chosen)

    def _connect_live_preferences(self):
        self._pending_theme=None
        self._theme_commit_timer=QTimer(self)
        self._theme_commit_timer.setSingleShot(True)
        self._theme_commit_timer.timeout.connect(self._commit_pending_theme)
        self._theme_segment.selection_settled.connect(self._schedule_theme_commit)
        self.magnetic_editor.changed.connect(lambda:self._queue_preferences(magnetic_edges=self.magnetic_editor.values()))
        for control,key in ((self.view_combo,'view_mode'),
                            (self.capture_mode_combo,'capture_mode'),(self.trigger_view_combo,'trigger_view')):
            control.currentIndexChanged.connect(lambda _,control=control,key=key:self._queue_preferences(**{key:control.currentData()}))
        for control,key in ((self.startup_checkbox,'autostart'),(self.keep_empty_handle_checkbox,'keep_empty_handle')):
            control.toggled.connect(lambda value,key=key:self._queue_preferences(**{key:value}))
        for control in (self.dock_position_spin,self.dock_length_spin,self.dock_thickness_spin,self.dock_opacity_spin):
            control.valueChanged.connect(self._queue_dock_preferences)
        self.dock_edge_combo.currentIndexChanged.connect(self._queue_dock_preferences)
        self.trigger_visible_checkbox.toggled.connect(self._queue_dock_preferences)
        self.display_trigger_editor.profiles_changed.connect(self._queue_dock_preferences)
        self.shake_sensitivity_spin.valueChanged.connect(lambda value:self._queue_preferences(shake_sensitivity=value))
        self.folder_edit.editingFinished.connect(lambda:self._queue_preferences(capture_dir=self.folder_edit.text()))
        for editor in (self.shelf_shortcut_edit,self.overview_shortcut_edit):
            editor.editingFinished.connect(self._commit_shortcuts)

    def _request_theme(self,*_):
        if self._loading_values:return
        self._theme_commit_timer.stop()
        self._pending_theme=self.theme_combo.currentData()
        if not self._theme_segment.selection_is_moving():
            self._commit_pending_theme()

    def _schedule_theme_commit(self):
        if self._pending_theme is not None:
            # Give Qt a frame to present the settled pill before repolishing the window.
            self._theme_commit_timer.start(16)

    def _commit_pending_theme(self):
        theme=getattr(self,'_pending_theme',None)
        if theme is None:return
        self._pending_theme=None
        self._theme_commit_timer.stop()
        self.apply_theme(theme)
        self._queue_preferences(theme=theme)

    def _queue_dock_preferences(self,*_):
        if not self._loading_values:self._queue_preferences(**self._dock_values())

    def _queue_preferences(self,**values):
        if self._loading_values or not hasattr(self,'_preference_writer'):return
        changed={key:value for key,value in values.items()
                 if value!=(str(self.store.capture_dir) if key=='capture_dir' else getattr(self.store,key))}
        if self._preference_writer.busy:changed=values
        if changed:self._preference_writer.request(**changed)

    def _commit_shortcuts(self):
        try:
            values={key:normalize_shortcut(getattr(self,key+'_edit').keySequence())
                    for key in ('shelf_shortcut','overview_shortcut')}
            if values['shelf_shortcut']==values['overview_shortcut']:
                raise ValueError('打开搁架和打开总览需要使用不同的快捷键。')
            if self.shortcut_validator is not None:
                error=self.shortcut_validator(values)
                if error:raise ValueError(error)
            self._queue_preferences(**values)
        except (ValueError,RuntimeError) as error:
            self.error_label.setText(str(error));self.error_label.show()

    def _preferences_completed(self,keys,error):
        if 'clipboard_history_dir' in keys:
            self.history_folder_edit.setText(self.store.clipboard_history_dir)
            self.history_browse.setText('更改位置');self.history_browse.setEnabled(True)
        if error:
            if not self._preference_writer.busy:
                controls={'autostart':self.startup_checkbox,'keep_empty_handle':self.keep_empty_handle_checkbox,
                    'clipboard_sync_enabled':self.clipboard_sync_checkbox,'clipboard_success_notice':self.clipboard_success_checkbox,
                    'clipboard_history_enabled':self.clipboard_history_checkbox,
                    'automatic_updates':self.automatic_updates_checkbox}
                for key in keys:
                    if key in controls:
                        control=controls[key];blocked=control.blockSignals(True)
                        control.setChecked(getattr(self.store,key));control.blockSignals(blocked)
            self.error_label.setText(error);self.error_label.show()
        else:self.error_label.clear();self.error_label.hide()
        if not self._preference_writer.busy:
            if 'theme' in keys and self._pending_theme is None:
                self._loading_values=True
                try:self.theme_combo.setCurrentIndex(1 if self.store.theme=='dark' else 0)
                finally:self._loading_values=False
            self._sync_direction_controls();self._refresh_translation_preferences()
            if set(keys)-{'magnetic_edges','translation_rules'} and self._pending_theme is None:self.apply_theme(self.store.theme)

    def save(self):
        """Compatibility entry point: apply edited values without closing."""
        try:
            values = self.draft()
            if values["shelf_shortcut"] == values["overview_shortcut"]:
                raise ValueError("打开搁架和打开总览需要使用不同的快捷键。")
            if self.shortcut_validator is not None and any(values[key]!=getattr(self.store,key) for key in ('shelf_shortcut','overview_shortcut')):
                error = self.shortcut_validator(values)
                if error:
                    raise ValueError(error)
            changed={key:value for key,value in values.items()
                     if value!=(str(self.store.capture_dir) if key=='capture_dir' else getattr(self.store,key))}
            if changed:self._queue_preferences(**changed)
        except (OSError, ValueError, RuntimeError) as error:
            self.error_label.setText(str(error) or "设置未能保存，请重试。")
            self.error_label.show()
            return
        self._preference_writer.flush()

    def draft(self):
        """Return the form values without committing preferences or new behavior."""
        return {"theme": self.theme_combo.currentData(), "accent_color":self._draft_accent, "magnetic_edges":self.magnetic_editor.values(), "capture_dir": self.folder_edit.text(),
                "capture_mode": self.capture_mode_combo.currentData(),
                "keep_empty_handle": self.keep_empty_handle_checkbox.isChecked(),
                "trigger_view": self.trigger_view_combo.currentData(),
                "shake_sensitivity": self.shake_sensitivity_spin.value(),
                "autostart": self.startup_checkbox.isChecked(), "view_mode": self.view_combo.currentData(),
                "shelf_shortcut": normalize_shortcut(self.shelf_shortcut_edit.keySequence()),
                "overview_shortcut": normalize_shortcut(self.overview_shortcut_edit.keySequence()),
                **self._dock_values()}

    def apply_theme(self, theme):
        from theme_accent import current
        if getattr(self,'_applied_settings_theme',None)==theme and getattr(self,'_applied_settings_accent',None)==current():
            return
        self._applied_settings_theme=theme
        self._applied_settings_accent=current()
        if hasattr(self,'scroll'):
            from settings_navigation import _stop_bounce
            _stop_bounce(self.scroll)
        dark = theme == "dark"
        self.category_list.set_selection_theme(theme)
        if hasattr(self,'category_rail'):self.category_rail.dark=dark;self.category_rail.update()
        self.surface.dark = dark
        self.surface.update()
        self.body.apply_theme(theme)
        if hasattr(self,'display_trigger_editor'):self.display_trigger_editor.apply_theme(theme)
        if hasattr(self,'magnetic_editor'):self.magnetic_editor.apply_theme(theme)
        for button in getattr(self,'accent_presets',{}).values():button.dark=dark;button.update()
        shadow=self.surface.graphicsEffect()
        if isinstance(shadow,QGraphicsDropShadowEffect):
            from surface_morph import neutral_shadow_color
            shadow.setColor(neutral_shadow_color(QColor(0,0,0,107) if dark else QColor(15,23,42,41)))
        for combo in (self.theme_combo, self.view_combo, self.dock_edge_combo, self.capture_mode_combo, self.trigger_view_combo):
            combo.dark = dark
            combo.update()
        for editor in (self.shelf_shortcut_edit,self.overview_shortcut_edit):editor.dark=dark;editor.update()
        for editor in (self.folder_edit,self.history_folder_edit):
            editor.dark=dark;editor.update()
        if hasattr(self,'translation_language'):
            self.translation_language.dark = dark
            self.translation_language.update()
        for field in (self.dock_position_spin, self.dock_length_spin, self.dock_thickness_spin, self.dock_opacity_spin, self.shake_sensitivity_spin):
            field.dark = dark
            field.update()
        self.shake_sensitivity_reset_button.dark = dark
        self.shake_sensitivity_reset_button.update()
        self.close_button.dark = dark
        self.close_button.update()
        from ui_transitions import SelectionSurface
        for group in self.findChildren(SelectionSurface,'settingsSegment'):group.set_selection_theme(theme)
        for button in self.findChildren(QPushButton,'settingsSegmentButton'):
            button.setProperty('referenceTheme',theme);button.update()
        self.trigger_visible_checkbox.dark = dark
        self.trigger_visible_checkbox.update()
        self.update_activity.dark = dark
        self.update_activity.update()
        tokens = ui_colors(theme)
        bg, card, ink, secondary = (tokens[k] for k in ('background','card','text','secondary'))
        edge, indicator_edge, field, hover = (tokens[k] for k in ('border','input_border','input','hover'))
        style=f"""
            QDialog#flickdockSettings {{background:transparent;color:{ink};}}
            QFrame#settingsSurface {{background:transparent;border:0;}}
            QScrollArea#settingsScroll {{background:transparent;border:0;}}
            QWidget#settingsViewport {{background:{tokens['window_backdrop']};border:0;}}
            QScrollArea#settingsScroll QScrollBar:vertical {{width:6px;background:transparent;border:0;}}
            QScrollArea#settingsScroll QScrollBar::handle:vertical {{background:transparent;min-height:28px;}}
            QScrollArea#settingsScroll QScrollBar::add-line:vertical, QScrollArea#settingsScroll QScrollBar::sub-line:vertical {{height:0;}}
            QScrollArea#settingsScroll QScrollBar::add-page:vertical, QScrollArea#settingsScroll QScrollBar::sub-page:vertical {{background:transparent;}}
            QDialog#flickdockSettings QLabel, QDialog#flickdockSettings QCheckBox {{color:{ink};font-size:13px;background:transparent;}}
            QDialog#flickdockSettings QLabel#settingsTitle {{font-size:22px;font-weight:600;}}
            QDialog#flickdockSettings QLabel#settingsSection {{font-size:14px;font-weight:600;}}
            QDialog#flickdockSettings QLabel#settingsVersion {{color:{secondary};font-size:12px;}}
            QDialog#flickdockSettings QLabel#settingsUpdateStatus {{color:{secondary};font-size:12px;}}
            QDialog#flickdockSettings QLabel#settingsDetail {{color:{secondary};font-size:12px;}}
            QFrame#settingsCard {{background:transparent;border:0;}}
            QDialog#flickdockSettings QLineEdit, QDialog#flickdockSettings QComboBox, QDialog#flickdockSettings QSpinBox {{background:{field};color:{ink};border:1px solid {edge};border-radius:8px;padding:7px 10px;font-size:13px;}}
            QDialog#flickdockSettings QKeySequenceEdit {{background:transparent;color:{ink};border:0;font-size:13px;}}
            QDialog#flickdockSettings QKeySequenceEdit QLineEdit {{border:0;background:transparent;padding:5px 8px;}}
            QDialog#flickdockSettings QLineEdit:focus, QDialog#flickdockSettings QComboBox:focus, QDialog#flickdockSettings QSpinBox:focus, QDialog#flickdockSettings QKeySequenceEdit:focus {{border-color:#5d9eeb;}}
            QDialog#flickdockSettings QSpinBox QLineEdit {{border:0;background:transparent;padding:0;}}
            QDialog#flickdockSettings QSpinBox::up-button {{subcontrol-origin:border;subcontrol-position:top right;width:22px;border:0;background:transparent;}}
            QDialog#flickdockSettings QSpinBox::down-button {{subcontrol-origin:border;subcontrol-position:bottom right;width:22px;border:0;background:transparent;}}
            QDialog#flickdockSettings QSpinBox::up-arrow, QDialog#flickdockSettings QSpinBox::down-arrow {{image:none;width:0;height:0;}}
            QDialog#flickdockSettings QSlider::groove:horizontal {{height:4px;background:transparent;border:0;}}
            QDialog#flickdockSettings QSlider::sub-page:horizontal {{background:transparent;}}
            QDialog#flickdockSettings QSlider::handle:horizontal {{width:16px;margin:-6px 0;background:transparent;border:0;}}
            QDialog#flickdockSettings QComboBox QAbstractItemView {{background:{card};color:{ink};selection-background-color:{hover};selection-color:{ink};border:1px solid {edge};padding:5px;}}
            QDialog#flickdockSettings QComboBox::drop-down {{border:0;width:28px;background:transparent;}}
            QDialog#flickdockSettings QComboBox::down-arrow {{image:none;}}
            QDialog#flickdockSettings QPushButton {{background:{card};color:{ink};border:1px solid {edge};border-radius:8px;padding:5px 12px;font-size:13px;}}
            QDialog#flickdockSettings QPushButton:hover {{background:{hover};border-color:{edge};}}
            QDialog#flickdockSettings QPushButton:pressed {{background:{tokens['selected']};color:{ink};}}
            QDialog#flickdockSettings QPushButton:focus {{border-color:#5d9eeb;}}
            QDialog#flickdockSettings QPushButton:disabled {{color:{secondary};background:{field};border-color:{edge};}}
            QDialog#flickdockSettings QPushButton#settingsSave {{background:#2584ed;color:white;border-color:#2584ed;}}
            QDialog#flickdockSettings QPushButton#settingsSave:hover {{background:#3694fa;}}
            QDialog#flickdockSettings QPushButton#settingsSave:pressed {{background:#176ac4;}}
            QDialog#flickdockSettings QPushButton#settingsAuthor {{background:transparent;color:{secondary};border:0;padding:5px 0;}}
            QDialog#flickdockSettings QPushButton#settingsAuthor:hover {{color:{ink};}}
            QDialog#flickdockSettings QPushButton#settingsClose {{background:transparent;border:0;border-radius:10px;padding:0;}}
            QDialog#flickdockSettings QPushButton#settingsClose:hover {{background:{hover};}}
            QDialog#flickdockSettings QPushButton#settingsClose:pressed {{background:{edge};}}
            QDialog#flickdockSettings QPushButton#settingsClose:focus {{border:0;}}
            QDialog#flickdockSettings QCheckBox {{spacing:10px;}}
            QDialog#flickdockSettings QCheckBox::indicator {{width:17px;height:17px;border:1px solid {indicator_edge};border-radius:5px;background:{field};}}
            QDialog#flickdockSettings QCheckBox::indicator:checked {{background:#2584ed;border-color:#2584ed;}}
            QDialog#flickdockSettings QLabel#settingsError {{color:{'#ff9b9b' if dark else '#b9404c'};font-size:12px;}}
        """
        for button in self.findChildren(QPushButton):
            button.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        radius=12 if sys.platform=='darwin' else 8
        ref_card=ui_colors(theme)['card']
        ref_edge=tokens['border']
        ref_control=tokens['control']
        ref_input=ui_colors(theme)['input']
        from native_ui_common import colors
        semantic=colors(theme)
        style+=f'''
            QListWidget#settingsCategories {{background:transparent;color:{semantic['secondary']};border:0;font-size:13px;padding:4px;outline:0;}}
            QListWidget#settingsCategories::item {{padding:12px 11px;border:0;margin-bottom:4px;background:transparent;}}
            QListWidget#settingsCategories::item:hover {{background:transparent;}}
            QListWidget#settingsCategories::item:selected {{background:transparent;color:{semantic['on_action']};}}
            QListWidget#settingsCategories::item:focus {{border:0;}}
            QDialog#flickdockSettings QLabel,QDialog#flickdockSettings QCheckBox {{font-size:12px;}}
            QDialog#flickdockSettings QLabel#settingsTitle {{font-size:15px;font-weight:600;}}
            QDialog#flickdockSettings QLabel#settingsSection {{font-size:12px;font-weight:600;}}
            QDialog#flickdockSettings QLabel#settingsVersion {{background:transparent;padding:2px 8px;border:0;}}
            QFrame#settingsCard {{background:transparent;border:0;}}
            QFrame#settingsInset {{background:transparent;border:0;}}
            QFrame#settingsSegment {{background:transparent;border:0;}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton {{background:transparent;border:0;border-radius:{semantic['radius_control']}px;padding:4px 3px;font-size:12px;color:{secondary};}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:checked {{background:transparent;border:0;color:{semantic['segment_selected_ink']};font-weight:500;}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:hover:enabled {{background:{'#3A3A3A' if dark else '#DCDCDC'};color:{semantic['text']};}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:checked:hover:enabled {{background:{'#404040' if dark else '#E5E5E5'};border:1px solid {semantic['hover_border']};}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton[segmentHover="true"]:enabled {{background:{'#3A3A3A' if dark else '#DCDCDC'};color:{semantic['text']};}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton[segmentHover="true"]:checked:enabled {{background:{'#404040' if dark else '#E5E5E5'};border:1px solid {semantic['hover_border']};}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:pressed:enabled {{background:{'#525252' if dark else '#D4D4D4'};}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:disabled,QDialog#flickdockSettings QPushButton#settingsSegmentButton:checked:disabled {{background:{'#242424' if dark else '#F6F6F6'};border:1px solid {'#303030' if dark else '#EEEEEE'};color:{'#737373' if dark else '#B8B8B8'};}}
            QDialog#flickdockSettings QPushButton#settingsLink {{background:transparent;border:0;padding:0;font-size:11px;color:#0A84FF;}}
            QDialog#flickdockSettings QPushButton#settingsLink:hover:enabled {{background:{semantic['control_hover']};}}
            QDialog#flickdockSettings QPushButton#settingsLink:pressed:enabled {{background:{semantic['control_pressed']};}}
            QDialog#flickdockSettings QPushButton#settingsReset:hover:enabled {{background:{semantic['control_hover']};}}
            QDialog#flickdockSettings QPushButton#settingsReset:pressed:enabled {{background:{semantic['control_pressed']};}}
            QDialog#flickdockSettings QPushButton#settingsUpdate,QDialog#flickdockSettings QPushButton#settingsSave {{background:#0A84FF;color:#FFFFFF;border:0;font-size:12px;padding:5px 12px;}}
            QDialog#flickdockSettings QPushButton#settingsClose {{border-radius:8px;padding:0;}}
            QDialog#flickdockSettings QLineEdit,QDialog#flickdockSettings QComboBox,QDialog#flickdockSettings QSpinBox {{background:{ref_input};border:1px solid {semantic['input_border']};font-size:12px;padding:3px 8px;}}
            QDialog#flickdockSettings QPushButton#settingsColorButton {{background:{ref_input};border:1px solid {semantic['input_border']};border-radius:{semantic['radius_control']}px;padding:3px 8px;font-size:11px;}}
            QDialog#flickdockSettings QPushButton#settingsColorButton:hover {{background:{semantic['hover']};}}
            QDialog#flickdockSettings QPushButton#settingsColorButton:pressed {{background:{semantic['selected']};}}
            QDialog#flickdockSettings QPushButton#settingsColorButton:focus {{border:1px solid {semantic['ring']};}}
            QDialog#flickdockSettings QSpinBox QLineEdit {{padding:0;border:0;}}
            QDialog#flickdockSettings QKeySequenceEdit {{background:transparent;border:0;font-size:12px;}}
            QDialog#flickdockSettings QKeySequenceEdit QLineEdit {{padding:2px 5px;}}
            QDialog#flickdockSettings QPushButton {{font-size:12px;padding:4px 10px;background:{ref_control};border:0;}}
            QFrame#settingsFooter {{border-top:1px solid {ref_edge};background:transparent;border-bottom-left-radius:{RADIUS_WINDOW_PX}px;border-bottom-right-radius:{RADIUS_WINDOW_PX}px;}}
        '''
        for switch in self.findChildren(SettingsToggleSwitch):switch.dark=dark;switch.update()
        style+=f'''
            QDialog#flickdockSettings QLabel,QDialog#flickdockSettings QCheckBox {{font-size:13px;}}
            QDialog#flickdockSettings QLabel#settingsTitle {{font-size:16px;font-weight:600;}}
            QDialog#flickdockSettings QLabel#settingsSection {{font-size:13px;font-weight:600;}}
            QDialog#flickdockSettings QLabel#settingsDetail {{font-size:12px;color:{semantic['secondary']};}}
            QDialog#flickdockSettings QLabel#settingsVersion {{font-size:12px;}}
            QDialog#flickdockSettings QPushButton {{border:1px solid transparent;}}
            QDialog#flickdockSettings QPushButton:pressed {{background:{semantic['selected']};}}
            QDialog#flickdockSettings QPushButton:focus {{border-color:transparent;}}
            QDialog#flickdockSettings QPushButton[keyboardFocus="true"] {{border:1px solid {semantic['ring']};}}
            QDialog#flickdockSettings QLineEdit:focus,QDialog#flickdockSettings QComboBox:focus,QDialog#flickdockSettings QSpinBox:focus,QDialog#flickdockSettings QKeySequenceEdit:focus {{border:1px solid {semantic['ring']};}}
            QDialog#flickdockSettings QCheckBox::indicator:checked {{background:{semantic['action']};border-color:{semantic['action']};}}
            QDialog#flickdockSettings QPushButton#settingsUpdate {{background:{ref_control};color:{ink};}}
            QDialog#flickdockSettings QPushButton#settingsUpdate:hover {{background:{semantic['hover']};}}
            QDialog#flickdockSettings QPushButton#settingsUpdate:pressed {{background:{semantic['selected']};}}
            QDialog#flickdockSettings QPushButton#settingsSave {{background:{semantic['action']};color:{semantic['on_action']};}}
            QDialog#flickdockSettings QPushButton#settingsSave:hover:enabled {{background:{semantic['action_hover']};color:{semantic['on_action']};}}
            QDialog#flickdockSettings QPushButton#settingsSave:pressed {{background:{semantic['action_pressed']};color:{semantic['on_action']};}}
            QDialog#flickdockSettings QPushButton#settingsSave:disabled {{background:{semantic['control']};color:{semantic['muted']};}}
            QDialog#flickdockSettings QPushButton#settingsUpdate[updateAvailable="true"] {{background:{'#30D158' if dark else '#168545'};color:{'#102318' if dark else '#FFFFFF'};}}
            QDialog#flickdockSettings QPushButton#settingsUpdate[updateAvailable="true"]:hover {{background:{'#43DC6A' if dark else '#12733C'};}}
            QDialog#flickdockSettings QPushButton#settingsLink {{color:{semantic['link']};}}
            QWidget#settingsToggleOption {{background:transparent;border:0;}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:checked,
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:checked:hover,
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:checked:pressed,
            QDialog#flickdockSettings QPushButton#settingsSegmentButton[segmentHover="true"]:checked:enabled,
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:checked:disabled {{background:transparent;border-color:transparent;}}
            QDialog#flickdockSettings QPushButton#settingsSegmentButton:checked[keyboardFocus="true"] {{border:1px solid {semantic['ring']};}}
            QDialog#flickdockSettings QLineEdit[settingsRoundedField="true"],
            QDialog#flickdockSettings QSpinBox[settingsRoundedField="true"] {{background:transparent;border:0;padding:4px 10px;}}
            QDialog#flickdockSettings QComboBox[settingsRoundedField="true"] {{background:transparent;border:0;padding:4px 32px 4px 12px;}}
            QDialog#flickdockSettings QLineEdit[settingsRoundedField="true"]:focus,
            QDialog#flickdockSettings QComboBox[settingsRoundedField="true"]:focus,
            QDialog#flickdockSettings QSpinBox[settingsRoundedField="true"]:focus,
            QDialog#flickdockSettings QKeySequenceEdit:focus {{border:0;}}
        '''
        style+=f"QDialog#flickdockSettings QLineEdit#settingsCapturePath,QDialog#flickdockSettings QLineEdit#settingsHistoryPath{{font-family:{font_css_stack(technical=True)};}}"
        from native_ui_common import readable_qss,apply_widget_theme_style
        style=readable_qss(style,compact=True)
        apply_widget_theme_style(self,style)
        for card in self.findChildren(_SettingsCard):card.dark=dark;card.update()
        if self.license_dialog is not None:
            self.license_dialog.apply_theme(theme)
        if self.author_dialog is not None:
            self.author_dialog.apply_theme(theme)
        if self._account_panel is not None and hasattr(self._account_panel, "apply_theme"):
            self._account_panel.apply_theme(theme)
        if self._lan_panel is not None and hasattr(self._lan_panel, "apply_theme"):
            self._lan_panel.apply_theme(theme)
