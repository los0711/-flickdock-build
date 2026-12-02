"""Per-display trigger drafts keyed by stable OS identity, never screen order."""
from __future__ import annotations
import hashlib,re
from PySide6.QtCore import Qt,Signal,QSignalBlocker,QTimer
from PySide6.QtGui import QGuiApplication,QColor,QIcon,QPainter,QPixmap,QPen
from PySide6.QtWidgets import QWidget,QStackedWidget,QVBoxLayout,QHBoxLayout,QGridLayout,QLabel,QPushButton,QColorDialog,QAbstractSpinBox

FIELDS=('dock_edge','dock_position','dock_length','dock_thickness','trigger_visible','dock_color','dock_opacity')
PROFILE_FIELDS={'edge':'dock_edge','position':'dock_position','length':'dock_length','thickness':'dock_thickness','color':'dock_color','opacity':'dock_opacity'}
RANGES={'position':(0,100),'length':(32,600),'thickness':(2,40),'opacity':(0,100)}


def trigger_active(values):
    """The enable switch gates hit-testing as well as the painted strip."""
    return bool(values.get('enabled',True) and values.get('trigger_visible',True))


def display_id(screen):
    values=[str(getattr(screen,name,lambda:'')() or '') for name in ('name','manufacturer','model','serialNumber')]
    identity=values[1:] if values[3] and values[3].strip('0 -') else values
    return hashlib.sha256('\0'.join(identity).encode('utf8')).hexdigest()[:24]


def validate_profiles(value):
    if not isinstance(value,dict) or len(value)>64:raise ValueError('显示器设置无效。')
    result={}
    for key,row in value.items():
        if not isinstance(key,str) or len(key)!=24 or any(c not in '0123456789abcdef' for c in key) or not isinstance(row,dict):raise ValueError('显示器设置无效。')
        if type(row.get('enabled')) is not bool or row.get('edge') not in ('left','right','top','bottom') or type(row.get('position')) is not int or not 0<=row['position']<=100:raise ValueError('显示器位置无效。')
        clean={name:row[name] for name in ('enabled','edge','position')}
        for field,(low,high) in RANGES.items():
            if field in row:
                if type(row[field]) is not int or not low<=row[field]<=high:raise ValueError('显示器触发条参数无效。')
                clean[field]=row[field]
        if 'length_percent' in row:
            if type(row['length_percent']) is not int or not 1<=row['length_percent']<=100:raise ValueError('触发区域长度比例无效。')
            clean['length_percent']=row['length_percent']
        if 'length_pixels' in row:
            if type(row['length_pixels']) is not int or not 1<=row['length_pixels']<=32768:raise ValueError('触发区域像素长度无效。')
            clean['length_pixels']=row['length_pixels']
        if 'color' in row:
            if not isinstance(row['color'],str) or not re.fullmatch(r'#[0-9a-fA-F]{6}',row['color']):raise ValueError('显示器标记颜色无效。')
            clean['color']=row['color'].lower()
        result[key]=clean
    return result


def display_values(store,screen,defaults=None):
    values={key:(defaults[key] if defaults and key in defaults else getattr(store,key)) for key in FIELDS}
    profiles=defaults.get('display_triggers',store.display_triggers) if defaults is not None else store.display_triggers
    row=profiles.get(display_id(screen))
    if row:
        values.update({target:row[key] for key,target in PROFILE_FIELDS.items() if key in row})
        values['enabled']=row['enabled']
        if 'length_percent' in row:
            area=screen.geometry();along=area.height() if values['dock_edge'] in ('left','right') else area.width()
            values['dock_length']=max(1,round(along*row['length_percent']/100))
            values['_length_percent']=row['length_percent']
            values['_full_screen_edge']=True
        elif 'length_pixels' in row:
            values['dock_length']=row['length_pixels'];values['_length_pixels']=row['length_pixels'];values['_full_screen_edge']=True
    else:values['enabled']=display_id(screen)==display_id(QGuiApplication.primaryScreen())
    return values


class DisplayGroup(QWidget):
    changed=Signal()
    geometry_changed=Signal()

    def __init__(self,name,values,parent,screen):
        from app_settings import SettingsToggleSwitch,SettingsSpinBox,SettingsSlider,_SettingsDivider,_SettingsParamCell
        from monitor_diagram import MonitorDiagram,edge_choices
        super().__init__(parent)
        self.controls={};self.sliders={};self.display=screen
        self.color=values['dock_color'];self.selected=values['dock_edge']
        self._percent_mode=False;self._pixels_mode=False;self._loading=False;self._columns=None
        box=QVBoxLayout(self);box.setContentsMargins(0,0,0,0);box.setSpacing(12)
        self.diagram=MonitorDiagram(self,mode='trigger');box.addWidget(self.diagram)
        self.diagram.edge_clicked.connect(self.set_edge)
        box.addWidget(_SettingsDivider(self))
        directions,self.edge_buttons=edge_choices(self,self.set_edge)
        row=QHBoxLayout();row.setSpacing(10);row.addLayout(directions);row.addStretch(1)
        self.edge_label=QLabel(self);row.addWidget(self.edge_label)
        self.toggle=SettingsToggleSwitch('',self);self.toggle.setFixedSize(44,32)
        self.toggle.setAccessibleName(name+'启用触发条')
        self.toggle.setToolTip('开启或关闭这块显示器的触发条。')
        row.addWidget(self.toggle);box.addLayout(row)
        self.grid=QGridLayout();self.grid.setSpacing(10);self.panels=[]
        for key,label,suffix,help_text in (
            ('position','边缘位置',' %','沿选中边缘移动触发条，0% 和 100% 分别对应两端。'),
            ('length','触发区域长度',' %','按边缘比例设置长度，也可以直接输入像素。'),
            ('thickness','触发条厚度',' px','调整从屏幕边缘向内的触发距离。'),
            ('opacity','不透明度',' %','调整标记的可见度。使用边缘开关可停用该显示器的触发条。'),
        ):
            panel=_SettingsParamCell(self,role='card',radius=14)
            col=QVBoxLayout(panel);col.setContentsMargins(12,10,12,10);col.setSpacing(6)
            line=QHBoxLayout();caption=QLabel(label,panel);caption.setToolTip(help_text);line.addWidget(caption,1)
            spin=SettingsSpinBox(panel);spin.setFixedSize(84,28)
            spin.setButtonSymbols(QAbstractSpinBox.NoButtons);spin.setSuffix(suffix);spin.setAccessibleName(name+label)
            spin.setToolTip(help_text);spin.setAccessibleDescription(help_text);line.addWidget(spin);col.addLayout(line)
            slider=SettingsSlider(Qt.Horizontal,panel);slider.setFixedHeight(22)
            slider.setAccessibleName(name+label);slider.setToolTip(help_text)
            slider.valueCaption=lambda value,suffix=suffix:f'{value}{suffix}'
            col.addWidget(slider);self.panels.append(panel)
            if key=='length':
                self.length_percent=spin;self.percent_slider=slider
                spin.setRange(1,100);slider.setRange(1,100)
                pixels=QHBoxLayout();pixels.addWidget(QLabel('像素长度',panel),1)
                pixel_spin=SettingsSpinBox(panel);pixel_spin.setFixedSize(84,28)
                pixel_spin.setSuffix(' px');pixel_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
                pixel_spin.setAccessibleName(name+'触发区域像素长度')
                pixel_spin.setToolTip('使用具体像素设置长度。切换边缘会重新显示对应的百分比。')
                pixels.addWidget(pixel_spin);col.addLayout(pixels);self.controls[key]=pixel_spin
                spin.valueChanged.connect(slider.setValue);slider.valueChanged.connect(spin.setValue)
                spin.valueChanged.connect(self.percent_changed);pixel_spin.valueChanged.connect(self.legacy_length_changed)
            else:
                spin.setRange(*RANGES[key]);slider.setRange(*RANGES[key])
                spin.valueChanged.connect(slider.setValue);slider.valueChanged.connect(spin.setValue)
                spin.valueChanged.connect(self.changed);self.controls[key]=spin;self.sliders[key]=slider
        box.addLayout(self.grid)
        color_cell=_SettingsParamCell(self,role='card',radius=14)
        color_row=QHBoxLayout(color_cell);color_row.setContentsMargins(12,8,12,8)
        color_label=QLabel('标记颜色',color_cell);color_label.setObjectName('settingsDetail')
        color_row.addWidget(color_label,1)
        self.color_button=QPushButton(color_cell);self.color_button.setObjectName('settingsColorButton')
        self.color_button.setAutoDefault(False);self.color_button.setFixedSize(108,28)
        self.color_button.setAccessibleName(name+'标记颜色')
        self.color_button.setToolTip('更改此显示器上触发条的颜色。')
        self.color_button.clicked.connect(self.pick_color);color_row.addWidget(self.color_button)
        box.addWidget(color_cell)
        self._height_timer=QTimer(self);self._height_timer.setSingleShot(True)
        self._height_timer.timeout.connect(self.geometry_changed)
        self.toggle.toggled.connect(self.changed);self.changed.connect(self.refresh_diagram)
        self.load(values);self._adapt()

    def load(self,values):
        self._loading=True
        controls=[self.toggle,*self.controls.values()]
        for control in controls:control.blockSignals(True)
        along=max(self.display.geometry().width(),self.display.geometry().height())
        self.controls['length'].setRange(1,along)
        self.toggle.setChecked(values['enabled']);self.selected=values['dock_edge'];self.color=values['dock_color'];self._update_color()
        for key,control in self.controls.items():
            control.setValue(values[PROFILE_FIELDS[key]])
            if key in self.sliders:self.sliders[key].setValue(control.value())
        for control in controls:control.blockSignals(False)
        self._percent_mode='_length_percent' in values
        self._pixels_mode='_length_pixels' in values
        self.length_percent.blockSignals(True)
        area=self.display.geometry();along=area.height() if values['dock_edge'] in ('left','right') else area.width()
        self.length_percent.setValue(values.get('_length_percent',max(1,min(100,round(values['dock_length']/max(1,along)*100)))))
        self.percent_slider.setValue(self.length_percent.value());self.length_percent.blockSignals(False)
        self._loading=False;self.refresh_diagram()

    def profile(self):
        row=dict(enabled=self.toggle.isChecked(),edge=self.selected,color=self.color,**{key:control.value() for key,control in self.controls.items()})
        if self._percent_mode:row['length_percent']=self.length_percent.value()
        elif self._pixels_mode:row['length_pixels']=self.controls['length'].value()
        row['length']=max(32,min(600,row['length']))
        return row

    def set_edge(self,edge):
        if edge==self.selected:return
        self.selected=edge
        self.changed.emit()

    def percent_changed(self,*_):
        if self._loading:return
        self._percent_mode=True;self._pixels_mode=False
        area=self.display.geometry();along=area.height() if self.selected in ('left','right') else area.width()
        spin=self.controls['length']
        with QSignalBlocker(spin):spin.setValue(max(1,round(along*self.length_percent.value()/100)))
        self.changed.emit()

    def legacy_length_changed(self,*_):
        if self._loading:return
        self._pixels_mode=self._percent_mode or self._pixels_mode or not 32<=self.controls['length'].value()<=600
        self._percent_mode=False;self.changed.emit()

    def refresh_diagram(self):
        from magnetic_settings import LABELS,default_edges
        rows=default_edges();edge=self.selected;area=self.display.geometry()
        self.edge_buttons[edge].setChecked(True);self.edge_label.setText(LABELS[edge]+'触发条')
        along=area.height() if edge in ('left','right') else area.width()
        length=self.length_percent.value() if self._percent_mode else max(1,min(100,round(self.controls['length'].value()/max(1,along)*100)))
        if self._percent_mode:
            spin=self.controls['length']
            with QSignalBlocker(spin):spin.setValue(max(1,round(along*length/100)))
        if not self._percent_mode:
            self.length_percent.blockSignals(True);self.percent_slider.blockSignals(True)
            self.length_percent.setValue(length);self.percent_slider.setValue(length)
            self.length_percent.blockSignals(False);self.percent_slider.blockSignals(False)
        for key,row in rows.items():row['enabled']=key==edge
        rows[edge].update(length=length,position=round(length/2+(100-length)*self.controls['position'].value()/100),width=self.controls['thickness'].value())
        self.diagram.set_values(rows,self.toggle.isChecked(),edge,
                                marker=(self.color,self.controls['opacity'].value()))

    def _update_color(self):
        ratio=self.devicePixelRatioF();swatch=QPixmap(round(16*ratio),round(16*ratio));swatch.setDevicePixelRatio(ratio);swatch.fill(Qt.transparent)
        painter=QPainter(swatch);painter.setRenderHint(QPainter.Antialiasing);painter.setPen(QPen(QColor('#8793a3'),.7));painter.setBrush(QColor(self.color));painter.drawEllipse(1,1,14,14);painter.end()
        self.color_button.setText(self.color.upper());self.color_button.setIcon(QIcon(swatch))

    def pick_color(self):
        color=QColorDialog.getColor(QColor(self.color),self,'触发条标记颜色')
        if color.isValid():self.color=color.name();self._update_color();self.changed.emit()

    def resizeEvent(self,event):super().resizeEvent(event);self._adapt()
    def _adapt(self):
        columns=1 if self.width()<480 else 2
        if getattr(self,'_columns',None)==columns:return
        self._columns=columns
        for i,panel in enumerate(self.panels):self.grid.removeWidget(panel);self.grid.addWidget(panel,i//columns,i%columns)
        if hasattr(self,'_height_timer'):self._height_timer.start(0)

    def apply_theme(self,theme):
        from monitor_diagram import apply_edge_theme
        dark=theme=='dark'
        self.diagram.dark=dark;self.diagram.update()
        apply_edge_theme(self.edge_buttons,theme)
        for control in (self.toggle,self.length_percent,self.percent_slider,*self.controls.values(),*self.sliders.values()):
            control.dark=dark;control.update()


class DisplayTriggerEditor(QWidget):
    profiles_changed=Signal()
    geometry_changed=Signal()
    def __init__(self,store,parent=None):
        from app_settings import _SettingsDivider
        from monitor_diagram import display_picker
        super().__init__(parent)
        self.store=store;self.rows={};self._theme=store.theme;self._draft=store.display_triggers
        layout=QVBoxLayout(self);layout.setContentsMargins(14,12,14,14);layout.setSpacing(12)
        self._demo_enabled=store.trigger_visible;self._demo_view=store.trigger_view
        title=QLabel('各显示器触发条',self);title.setObjectName('settingsSection');layout.addWidget(title)
        layout.addWidget(_SettingsDivider(self))
        cell,self.screen_combo=display_picker(self);layout.addWidget(cell)
        self.pages=QStackedWidget(self);layout.addWidget(self.pages)
        hint=QLabel('每块显示器单独设置一条触发条。点击示意图选择停靠边缘，使用旁边的开关启用或停用。',self)
        hint.setObjectName('settingsDetail');hint.setWordWrap(True);layout.addWidget(hint)
        self.screen_combo.currentIndexChanged.connect(self._select_display)
        app=QGuiApplication.instance()
        app.screenAdded.connect(self.refresh);app.screenRemoved.connect(self.refresh);app.primaryScreenChanged.connect(self.refresh)
        self.refresh()

    def profiles(self):return {key:dict(row) for key,row in self._draft.items()}

    def load_values(self):
        self._draft=self.store.display_triggers
        self.refresh()

    def refresh(self,*_):
        screens=QGuiApplication.screens();primary=QGuiApplication.primaryScreen()
        screens=sorted(screens,key=lambda screen:screen is not primary)
        keys=[display_id(screen) for screen in screens]
        previous=self.screen_combo.currentData()
        for key in self.rows.keys()-set(keys):
            row=self.rows.pop(key);self.pages.removeWidget(row);row.deleteLater()
        with QSignalBlocker(self.screen_combo):
            self.screen_combo.clear()
            for screen,key in zip(screens,keys):
                values=display_values(self.store,screen,dict(display_triggers=self._draft))
                name=(screen.name() or '显示器')+(' · 主屏' if screen is primary else '')
                self.screen_combo.addItem(name,key)
                if key in self.rows:
                    row=self.rows[key];row.display=screen;row.load(values)
                else:
                    row=DisplayGroup(name,values,self.pages,screen)
                    self.rows[key]=row;self.pages.addWidget(row)
                    row.diagram.set_trigger_example(self._demo_enabled,self._demo_view)
                    row.changed.connect(lambda key=key:self.save(key))
                    row.geometry_changed.connect(self._refresh_height)
                    row.apply_theme(self._theme)
            self.screen_combo.setCurrentIndex(max(0,self.screen_combo.findData(previous)))
        self.rows={key:self.rows[key] for key in keys}
        self._select_display()

    def _select_display(self,*_):
        row=self.rows.get(self.screen_combo.currentData())
        if row is not None:self.pages.setCurrentWidget(row)
        self._refresh_height()

    def set_demo_options(self,enabled,view):
        self._demo_enabled=enabled;self._demo_view=view
        for row in self.rows.values():
            row.diagram.set_trigger_example(enabled,view)

    def _refresh_height(self):
        row=self.pages.currentWidget()
        self.pages.setFixedHeight(row.sizeHint().height() if row is not None else 0)
        self.layout().invalidate()
        height=self.layout().sizeHint().height()
        if height!=self.height() or self.minimumHeight()!=height:
            self.setFixedHeight(height);self.updateGeometry();self.geometry_changed.emit()

    def paintEvent(self,event):
        from native_ui_common import colors,paint_rounded_surface,qss_color
        c=colors(self._theme);painter=QPainter(self)
        paint_rounded_surface(painter,self.rect(),18,qss_color(c['subcard']),qss_color(c['border']))
        painter.end()

    def apply_theme(self,theme):
        self._theme=theme;self.screen_combo.dark=theme=='dark';self.screen_combo.update();self.update()
        for row in self.rows.values():row.apply_theme(theme)
        self._refresh_height()

    def save(self,key):
        self._draft[key]=self.rows[key].profile()
        self.profiles_changed.emit()
