# -*- coding: utf-8 -*-
"""
QGIS Interactive Ruler Plugin
Features:
1. A single toolbar button opens a small popup window
2. Straight mode: drag to measure a straight line
3. Path mode: click several points and measure the total path length
4. Layer-name box: type or paste a name before measuring; the
   measurements are grouped under that name and every finished line
   or path becomes its own layer named after its result
   (SITE C 1.82 km)
5. Arrow-line style from ruler.qlr with length labels
6. Auto-switch label m <-> km, or yd <-> mi when the Metric /
   Imperial radio in the launcher dialog is set to Imperial
7. Live distance balloon next to the cursor while dragging
8. Label font size and line width sliders: with a Ruler layer or
   group selected in the Layers panel they restyle those existing
   lines, otherwise they set the default for new measurements
9. Dark / light / red theme asked in a small window after each
   finished line or path, with the last choice pre-selected next time;
   existing lines are never recolored - redraw to change colours
10. Refuses to measure and warns when the project has no CRS, instead
    of showing a meaningless length
11. Optional auto-snap to feature vertices in visible layers (10 px)

Compatible: QGIS 3.x and 4.x (Qt 5 / Qt 6)
"""

import math

from qgis.PyQt.QtCore import Qt, QDate, QSizeF, QEvent, QVariant
from qgis.PyQt.QtGui import QColor, QFont, QIcon

try:
    from qgis.PyQt.QtWidgets import QAction  # Qt 5 / QGIS 3
except ImportError:
    
    from qgis.PyQt.QtGui import QAction

from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSlider,
    QVBoxLayout,
)
from qgis.gui import QgsRubberBand, QgsSnapIndicator

from qgis.core import (
    QgsProject,
    QgsLayerTreeGroup,
    QgsVectorLayer,
    QgsField,
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsPalLayerSettings,
    QgsVectorLayerSimpleLabeling,
    QgsTextFormat,
    QgsTextBackgroundSettings,
    QgsTextShadowSettings,
    QgsUnitTypes,
    QgsDistanceArea,
    QgsCoordinateTransform,
    QgsCoordinateReferenceSystem,
    QgsWkbTypes,
    QgsSnappingConfig,
    QgsSnappingUtils,
    QgsPointLocator,
    QgsMarkerLineSymbolLayer,
    QgsMarkerSymbol,
    QgsLineSymbol,
    QgsFilledMarkerSymbolLayer,
    QgsSettings,
    Qgis
)

from qgis.gui import QgsMapTool



LAYER_NAME_SETTINGS_KEY = "interactive_ruler/layer_name"
THEME_SETTINGS_KEY = "interactive_ruler/theme"
FONT_SIZE_SETTINGS_KEY = "interactive_ruler/label_font_size"
LINE_WIDTH_SETTINGS_KEY = "interactive_ruler/line_width"
UNITS_SETTINGS_KEY = "interactive_ruler/unit_system"
SHOW_BEARING_SETTINGS_KEY = "interactive_ruler/show_bearing"
AUTO_SNAP_SETTINGS_KEY = "interactive_ruler/auto_snap"

DEFAULT_LAYER_NAME = "Ruler"
DEFAULT_SHOW_BEARING = True
DEFAULT_AUTO_SNAP = False



METRIC = "metric"
IMPERIAL = "imperial"
UNIT_SYSTEMS = (METRIC, IMPERIAL)
DEFAULT_UNITS = METRIC

METRES_PER_YARD = 0.9144
YARDS_PER_MILE = 1760.0


RULER_LAYER_PROPERTY = "interactive_ruler_layer"

SNAP_TOLERANCE_PX = 10

# Saved straight-line label: length on the first line, bearing on the
# second, for example "10 km" / "(50.0°)". The field is NULL on path
# layers, on lines drawn with Show bearing unchecked, and on layers
# saved by earlier versions, so they keep the one-line label.
# char(10) is the line break; the degree sign is U+00B0 in the normal
# label font, never the Symbol font.
BEARING_LABEL_EXPRESSION = (
    "coalesce(\"Length\", '') || "
    "if(\"Bearing\" IS NULL, '', "
    "char(10) || '(' || format_number(\"Bearing\", 1) || '\u00b0)')"
)


LAYER_THEME_KEY = "interactive_ruler/theme"
LAYER_FONT_KEY = "interactive_ruler/label_font_size"
LAYER_WIDTH_KEY = "interactive_ruler/line_width"

DEFAULT_THEME = "dark"
DEFAULT_FONT_SIZE = 12       # points
DEFAULT_LINE_WIDTH = 2.0     # millimetres, arrow marker size

MIN_FONT_SIZE = 6
MAX_FONT_SIZE = 24
MIN_LINE_WIDTH = 0.5
MAX_LINE_WIDTH = 6.0


TOOLTIP_OFFSET_X = 14
TOOLTIP_OFFSET_Y = 18


PLUGIN_ICON = "icon.svg"


RUBBER_BAND_COLOR = QColor("red")


THEMES = {
    "dark": {
        "line_color": QColor(35, 35, 35),
    },
    "light": {
        "line_color": QColor(255, 255, 255),
    },
    "red": {
        "line_color": QColor("#e31a1c"),
    },
}

LABEL_TEXT_COLOR = QColor("black")
LABEL_BACKGROUND_COLOR = QColor(255, 255, 13)


# ---------------------------------------------------------
# SNAP HELPERS
# ---------------------------------------------------------
def layer_node_visible(node):
    """Effective visibility of a layer-tree node, including parents.

    A node's own isVisible() stays True when a parent group is
    unchecked, so the whole ancestor chain has to be checked.
    """

    while node is not None:
        if not node.itemVisibilityChecked():
            return False
        node = node.parent()
    return True


class RulerSnapFilter(QgsPointLocator.MatchFilter):
    """Reject hidden layers and rulers previously drawn by this plugin."""

    def acceptMatch(self, match):
        layer = match.layer()
        if layer is None:
            return False

        if layer.customProperty(RULER_LAYER_PROPERTY, False):
            return False

        root = QgsProject.instance().layerTreeRoot()
        node = root.findLayer(layer.id())
        return node is not None and layer_node_visible(node)


# ---------------------------------------------------------
# SETTINGS / STYLE HELPERS
# ---------------------------------------------------------
def current_settings():
    """Return (theme, font_size, line_width) saved in QSettings."""

    settings = QgsSettings()

    theme = settings.value(THEME_SETTINGS_KEY, DEFAULT_THEME, type=str)
    if theme not in THEMES:
        theme = DEFAULT_THEME

    font_size = settings.value(
        FONT_SIZE_SETTINGS_KEY, DEFAULT_FONT_SIZE, type=int
    )
    font_size = int(min(MAX_FONT_SIZE, max(MIN_FONT_SIZE, font_size)))

    line_width = settings.value(
        LINE_WIDTH_SETTINGS_KEY, DEFAULT_LINE_WIDTH, type=float
    )
    line_width = float(
        min(MAX_LINE_WIDTH, max(MIN_LINE_WIDTH, line_width))
    )

    return theme, font_size, line_width


def save_settings(theme, font_size, line_width):
    settings = QgsSettings()

    settings.setValue(THEME_SETTINGS_KEY, theme)
    settings.setValue(FONT_SIZE_SETTINGS_KEY, int(font_size))
    settings.setValue(LINE_WIDTH_SETTINGS_KEY, float(line_width))


def current_units():
    """The saved unit system ('metric' or 'imperial')."""

    units = QgsSettings().value(
        UNITS_SETTINGS_KEY, DEFAULT_UNITS, type=str
    )

    if units not in UNIT_SYSTEMS:
        units = DEFAULT_UNITS

    return units


def save_units(units):
    if units not in UNIT_SYSTEMS:
        units = DEFAULT_UNITS

    QgsSettings().setValue(UNITS_SETTINGS_KEY, units)


def current_show_bearing():
    """Whether new straight-line labels should include the bearing."""

    return QgsSettings().value(
        SHOW_BEARING_SETTINGS_KEY, DEFAULT_SHOW_BEARING, type=bool
    )


def save_show_bearing(show):
    QgsSettings().setValue(SHOW_BEARING_SETTINGS_KEY, bool(show))


def current_auto_snap():
    """Whether new measurements should snap to visible vertices."""

    return QgsSettings().value(
        AUTO_SNAP_SETTINGS_KEY, DEFAULT_AUTO_SNAP, type=bool
    )


def save_auto_snap(snap):
    QgsSettings().setValue(AUTO_SNAP_SETTINGS_KEY, bool(snap))


def format_distance(dist_m, units=DEFAULT_UNITS):
    """*dist_m* metres as a short string in the chosen unit system.

    Metric shows metres below 1 km and kilometres above; imperial
    shows yards below 1 mile and miles above, so a measurement picks
    the same kind of readable unit in both systems.
    """

    if units == IMPERIAL:
        yards = dist_m / METRES_PER_YARD
        if yards >= YARDS_PER_MILE:
            return "%.2f mi" % (yards / YARDS_PER_MILE)
        return "%.0f yd" % yards

    if dist_m >= 1000:
        return "%.2f km" % (dist_m / 1000.0)
    return "%.0f m" % dist_m


def clamp_font_size(font_size):
    return int(min(MAX_FONT_SIZE, max(MIN_FONT_SIZE, int(font_size))))


def clamp_line_width(line_width):
    return float(
        min(MAX_LINE_WIDTH, max(MIN_LINE_WIDTH, float(line_width)))
    )


def clean_layer_name(name):
    """A usable layer name from *name* (blank or None -> 'Ruler')."""

    name = str(name or "").strip()
    return name or DEFAULT_LAYER_NAME


def unique_layer_name(base_name):
    """*base_name* with ' 2', ' 3', ... added until it is unused.

    The numbering follows the QGIS convention for pasted layers, so
    the Layers panel never ends up with two same-named layers.
    """

    base_name = clean_layer_name(base_name)

    taken = {
        layer.name()
        for layer in QgsProject.instance().mapLayers().values()
    }

    if base_name not in taken:
        return base_name

    number = 2
    while "%s %d" % (base_name, number) in taken:
        number += 1

    return "%s %d" % (base_name, number)


def layer_style(layer):
    """(theme, font_size, line_width) stored on a Ruler layer.

    Layers without stored values (e.g. from older plugin versions) fall
    back to the global default style.
    """

    theme = str(layer.customProperty(LAYER_THEME_KEY, "") or "")
    if theme not in THEMES:
        theme = DEFAULT_THEME

    try:
        font_size = clamp_font_size(
            layer.customProperty(LAYER_FONT_KEY, DEFAULT_FONT_SIZE)
        )
    except (TypeError, ValueError):
        font_size = DEFAULT_FONT_SIZE

    try:
        line_width = clamp_line_width(
            layer.customProperty(LAYER_WIDTH_KEY, DEFAULT_LINE_WIDTH)
        )
    except (TypeError, ValueError):
        line_width = DEFAULT_LINE_WIDTH

    return theme, font_size, line_width


def set_layer_style(layer, theme, font_size, line_width):
    """Store the style on *layer* (persisted in the project) and apply it."""

    if theme not in THEMES:
        theme = DEFAULT_THEME

    font_size = clamp_font_size(font_size)
    line_width = clamp_line_width(line_width)

    layer.setCustomProperty(LAYER_THEME_KEY, theme)
    layer.setCustomProperty(LAYER_FONT_KEY, font_size)
    layer.setCustomProperty(LAYER_WIDTH_KEY, line_width)

    apply_ruler_style(layer, theme, font_size, line_width)
    layer.triggerRepaint()


def is_ruler_layer(layer):
    """True for layers created by this plugin (any Ruler layer)."""

    if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
        return False

    if layer.customProperty(RULER_LAYER_PROPERTY, False):
        return True

    provider = layer.dataProvider()
    if provider is None or provider.name() != "memory":
        return False

    if QgsWkbTypes.geometryType(layer.wkbType()) != \
            QgsWkbTypes.GeometryType.LineGeometry:
        return False

    return layer.fields().lookupField("Length") != -1


def ruler_layers_in_group(group):
    """Ruler layers inside *group* (nested groups included).

    Lets the dialog restyle one site group or a whole day group
    without touching anything outside it.
    """

    layers = []

    for node in group.findLayers():
        layer = node.layer()
        if layer is not None and is_ruler_layer(layer):
            layers.append(layer)

    return layers


def apply_ruler_style(layer, theme, font_size, line_width):
    """Apply the arrow-line and length-label style to a Ruler layer.

    The style is created in code so the plugin works on any machine
    without needing the .qlr file next to the plugin.
    """

    theme_def = THEMES.get(theme, THEMES[DEFAULT_THEME])
    line_color = theme_def["line_color"]

    marker_size = max(MIN_LINE_WIDTH, min(MAX_LINE_WIDTH, line_width))

    marker_interval = max(1.0, marker_size * 1.5)

    # -----------------------------
    # LINE STYLE (repeated arrows)
    # -----------------------------
    line_symbol = QgsLineSymbol()
    while line_symbol.symbolLayerCount():
        line_symbol.deleteSymbolLayer(0)

    marker_symbol = QgsMarkerSymbol()
    while marker_symbol.symbolLayerCount():
        marker_symbol.deleteSymbolLayer(0)


    triangle = QgsFilledMarkerSymbolLayer()
    triangle.setShape(QgsFilledMarkerSymbolLayer.Shape.Triangle)
    triangle.setAngle(90.0)
    triangle.setSize(marker_size)
    triangle.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    triangle.setColor(line_color)
    triangle.setFillColor(line_color)
    triangle.setStrokeColor(line_color)

    marker_symbol.appendSymbolLayer(triangle)

    marker_line = QgsMarkerLineSymbolLayer()
    if hasattr(marker_line, "setPlacements"):
        marker_line.setPlacements(Qgis.MarkerLinePlacement.Interval)
    else:
        marker_line.setPlacement(QgsMarkerLineSymbolLayer.Placement.Interval)
    marker_line.setInterval(marker_interval)
    marker_line.setIntervalUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    if hasattr(marker_line, "setRotateSymbols"):
        marker_line.setRotateSymbols(True)
    else:
        marker_line.setRotateMarker(True)
    marker_line.setSubSymbol(marker_symbol)

    line_symbol.appendSymbolLayer(marker_line)

    layer.renderer().setSymbol(line_symbol)

    # -----------------------------
    # LABEL SETTINGS
    # -----------------------------
    settings = QgsPalLayerSettings()

    settings.enabled = True
    settings.fieldName = BEARING_LABEL_EXPRESSION
    settings.isExpression = True


    settings.placement = QgsPalLayerSettings.Placement.Horizontal


    try:
        placement_flags = (
            Qgis.LabelLinePlacementFlag.AboveLine |
            Qgis.LabelLinePlacementFlag.MapOrientation
        )
    except AttributeError:
        placement_flags = (
            QgsPalLayerSettings.LinePlacementFlags.AboveLine |
            QgsPalLayerSettings.LinePlacementFlags.MapOrientation
        )
    if hasattr(settings, "lineSettings"):
        line_settings = settings.lineSettings()
        line_settings.setPlacementFlags(placement_flags)
        settings.setLineSettings(line_settings)
    else:
        settings.placementFlags = placement_flags

    settings.dist = 0.0
    settings.distUnits = QgsUnitTypes.RenderUnit.RenderMillimeters
    settings.priority = 5

    # -----------------------------
    # TEXT FORMAT
    # -----------------------------
    text_format = QgsTextFormat()

    font_size = int(min(MAX_FONT_SIZE, max(MIN_FONT_SIZE, font_size)))

    font = QFont("Open Sans", font_size)
    font.setBold(True)
    text_format.setFont(font)
    text_format.setSize(font_size)
    text_format.setSizeUnit(QgsUnitTypes.RenderUnit.RenderPoints)
    text_format.setColor(LABEL_TEXT_COLOR)

    # -----------------------------
    # BACKGROUND (yellow with shadow)
    # -----------------------------
    background = QgsTextBackgroundSettings()
    background.setEnabled(True)
    background.setType(QgsTextBackgroundSettings.ShapeType.ShapeRectangle)
    background.setFillColor(LABEL_BACKGROUND_COLOR)
    background.setStrokeColor(QColor(128, 128, 128))
    background.setStrokeWidth(0.0)
    background.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderPoints)
    background.setSizeType(QgsTextBackgroundSettings.SizeType.SizeBuffer)
    background.setSize(QSizeF(0.0, 0.0))
    text_format.setBackground(background)

    shadow = QgsTextShadowSettings()
    shadow.setEnabled(True)
    shadow.setBlurRadius(1.5)
    shadow.setBlurRadiusUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    shadow.setOffsetDistance(1.0)
    shadow.setOffsetUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    shadow.setOffsetAngle(135)
    shadow.setColor(QColor(0, 0, 0))
    shadow.setOpacity(0.7)
    text_format.setShadow(shadow)

    settings.setFormat(text_format)

    # -----------------------------
    # APPLY LABELING
    # -----------------------------
    labeling = QgsVectorLayerSimpleLabeling(settings)

    layer.setLabeling(labeling)

    layer.setLabelsEnabled(True)

    # VERY IMPORTANT
    layer.triggerRepaint()


class RulerTooltip(QLabel):
    """Small floating distance balloon that follows the map cursor."""

    def __init__(self, canvas):
        super().__init__(canvas.viewport())

        self.canvas = canvas

        self.setObjectName("rulerTooltip")
        self.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setStyleSheet(
            "QLabel#rulerTooltip {"
            "background-color: #FFFFE1;"
            "color: #000000;"
            "border: 1px solid #000000;"
            "padding: 4px 6px;"
            "}"
        )

        font = self.font()
        font.setPointSize(9)
        self.setFont(font)

        self.hide()

    def show_text(self, text, canvas_pos):
        """Show *text* near *canvas_pos* (a point in canvas coordinates)."""

        if text != self.text():
            self.setText(text)
            self.adjustSize()

        parent = self.parentWidget()
        if parent is None:
            return

        anchor = parent.mapFromGlobal(self.canvas.mapToGlobal(canvas_pos))

        x = anchor.x() + TOOLTIP_OFFSET_X
        y = anchor.y() + TOOLTIP_OFFSET_Y

        width = self.width()
        height = self.height()
        max_x = max(2, parent.width() - width - 2)
        max_y = max(2, parent.height() - height - 2)

        if x > max_x:
            x = anchor.x() - width - TOOLTIP_OFFSET_X
        if y > max_y:
            y = anchor.y() - height - TOOLTIP_OFFSET_Y

        self.move(max(2, min(x, max_x)), max(2, min(y, max_y)))
        self.show()
        self.raise_()

    def hide_tooltip(self):
        self.hide()


class ThemePopup(QDialog):
    """Asks for the dark / light / red theme of a measurement.

    Shown after every line or path. The radio of the last used theme
    is pre-selected, so a run of same-coloured lines only needs one
    click / Enter per line.
    """

    def __init__(self, last_theme=DEFAULT_THEME, parent=None):
        super().__init__(parent)

        self.setWindowTitle("Interactive Ruler - theme")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        layout.addWidget(QLabel("Theme for this ruler:"))

        radio_row = QHBoxLayout()

        self.dark_radio = QRadioButton("Dark")
        self.dark_radio.setToolTip(
            "Black lines and arrows, best on light basemaps"
        )
        self.light_radio = QRadioButton("Light")
        self.light_radio.setToolTip(
            "White lines and arrows, best on dark basemaps "
            "such as Google Satellite"
        )
        self.red_radio = QRadioButton("Red")
        self.red_radio.setToolTip(
            "Red lines and arrows (#e31a1c), visible on most basemaps"
        )

        if last_theme == "light":
            self.light_radio.setChecked(True)
        elif last_theme == "red":
            self.red_radio.setChecked(True)
        else:
            self.dark_radio.setChecked(True)

        radio_row.addWidget(self.dark_radio)
        radio_row.addWidget(self.light_radio)
        radio_row.addWidget(self.red_radio)
        radio_row.addStretch(1)

        layout.addLayout(radio_row)

        button_row = QHBoxLayout()
        button_row.addStretch(1)

        self.ok_button = QPushButton("OK")
        self.ok_button.setObjectName("themeOkButton")
        self.ok_button.setDefault(True)
        self.ok_button.clicked.connect(self.accept)
        button_row.addWidget(self.ok_button)

        layout.addLayout(button_row)

        for radio in (self.dark_radio, self.light_radio, self.red_radio):
            if radio.isChecked():
                radio.setFocus()
                break

    def theme(self):
        if self.light_radio.isChecked():
            return "light"
        if self.red_radio.isChecked():
            return "red"
        return "dark"

    def keyPressEvent(self, event):

        if event.key() in (
                Qt.Key.Key_Return,
                Qt.Key.Key_Enter,
                Qt.Key.Key_Escape,
        ):
            self.accept()
            return

        super().keyPressEvent(event)


class HelpDialog(QDialog):
    """Small help window with usage notes for the Interactive Ruler."""

    def __init__(self, parent=None):
        super().__init__(parent)

        self.setWindowTitle("Interactive Ruler – Help")
        self.setModal(False)
        self.setMinimumWidth(420)
        self.setSizeGripEnabled(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        style_title = QLabel("<b>1. Ruler style sliders</b>")
        style_title.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(style_title)

        style_text = QLabel(
            "With a Ruler layer or group selected in the Layers panel, "
            "the sliders restyle those existing lines immediately. "
            "With nothing selected, they set the default for new "
            "measurements. The dark, light or red colours are asked in "
            "a small window after every line or path is finished; "
            "existing lines are never recoloured \u2013 redraw them to "
            "change colours."
        )
        style_text.setWordWrap(True)
        style_text_font = style_text.font()
        style_text_font.setPointSize(9)
        style_text.setFont(style_text_font)
        layout.addWidget(style_text)

        name_title = QLabel("<b>2. Layer name</b>")
        name_title.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(name_title)

        name_text = QLabel(
            "Every finished line or path becomes its own layer named "
            "after its result (for example \u201cSITE A 1.82 km\u201d) "
            "inside a group with this name under today\u2019s date.\n"
            "If you leave the layer name blank, it will be named as "
            "\u201cRuler\u201d."
        )
        name_text.setWordWrap(True)
        name_text_font = name_text.font()
        name_text_font.setPointSize(9)
        name_text.setFont(name_text_font)
        layout.addWidget(name_text)

        restyle_title = QLabel("<b>3. Adjusting style after drawing</b>")
        restyle_title.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(restyle_title)

        restyle_text = QLabel(
            "You can change the label font size and line width at any "
            "time after lines have been drawn:\n"
            "\u2022  Select a whole group (e.g. \u201cRuler1\u201d) in the "
            "Layers panel, then open the Interactive Ruler dialog and "
            "move the Label font size or Line width slider \u2013 the "
            "change is applied immediately to all rulers inside that "
            "group.\n"
            "\u2022  Select a single ruler layer (e.g. \u201cRuler1 "
            "2.85 km\u201d) in the Layers panel, then open the "
            "Interactive Ruler dialog and move the Label font size or "
            "Line width slider \u2013 the change is applied immediately "
            "to that line only."
        )
        restyle_text.setWordWrap(True)
        restyle_text_font = restyle_text.font()
        restyle_text_font.setPointSize(9)
        restyle_text.setFont(restyle_text_font)
        layout.addWidget(restyle_text)

        units_title = QLabel("<b>4. Units and bearing</b>")
        units_title.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(units_title)

        units_text = QLabel(
            "Pick Metric or Imperial in the launcher dialog. Metric "
            "shows metres below 1 km and kilometres above; Imperial "
            "shows yards below 1 mile and miles above. The choice is "
            "remembered and applies to the live cursor balloon, the "
            "length label and the layer name of new measurements. "
            "Lines drawn earlier keep the units they were drawn in.\n\n"
            "Use Show bearing on the right of the Units box to add the "
            "forward bearing below the length on new straight-line "
            "labels, for example (50.0°). It is remembered between "
            "sessions. Path measurements stay length-only, and labels "
            "already saved are never changed."
        )
        units_text.setWordWrap(True)
        units_text_font = units_text.font()
        units_text_font.setPointSize(9)
        units_text.setFont(units_text_font)
        layout.addWidget(units_text)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)


class RulerDialog(QDialog):
    """Launcher for the measuring modes, the style settings and the
    layer name.

    The sliders edit existing or future lines, depending on what is
    selected in the Layers panel when the dialog is opened:

    - with a Ruler layer (or a group holding Ruler layers) selected,
      the sliders restyle those existing lines live - each layer
      keeps its own theme, only font size and line width change,
    - with nothing selected, the sliders only set the default style
      used for lines drawn from now on.

    The dark / light / red colours are not chosen here: every finished
    line or path asks for its theme in a small popup window.

    The Metric / Imperial choice only affects measurements drawn from
    now on; labels already saved keep the units they were drawn in.

    The Show bearing checkbox controls whether new straight-line
    labels include the bearing line. The choice is remembered and
    never changes labels already saved.
    """

    def __init__(self, layer_name=DEFAULT_LAYER_NAME, parent=None,
                 iface=None):
        super().__init__(parent)

        self.iface = iface

        self.setWindowTitle("Interactive Ruler")
        self.setModal(True)
        self.setMinimumWidth(440)
        self.setSizeGripEnabled(False)

        self._selected_mode = None


        self.style_layers = self.selected_style_layers()

        if self.style_layers:
            _theme, font_size, line_width = layer_style(
                self.style_layers[0]
            )
        else:
            _theme, font_size, line_width = current_settings()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(10)

        intro = QLabel("Choose a measurement mode:")
        layout.addWidget(intro)

        button_row = QHBoxLayout()
        button_row.setSpacing(8)

        self.straight_button = QPushButton("I-Ruler")
        self.straight_button.setObjectName("straightButton")
        self.straight_button.setToolTip("Drag to measure a straight line")
        self.straight_button.setMinimumHeight(34)
        button_row.addWidget(self.straight_button)

        self.path_button = QPushButton("I-Ruler Path")
        self.path_button.setObjectName("pathButton")
        self.path_button.setToolTip(
            "Click points to measure a path; right-click or "
            "double-click to finish"
        )
        self.path_button.setMinimumHeight(34)
        button_row.addWidget(self.path_button)

        layout.addLayout(button_row)

        # -------------------------
        # RULER STYLE
        # -------------------------
        style_box = QGroupBox("Ruler style")
        style_box.setObjectName("styleBox")

        style_layout = QVBoxLayout(style_box)
        style_layout.setSpacing(8)

        font_row = QHBoxLayout()
        font_row.addWidget(QLabel("Label font size:"))

        self.font_slider = QSlider(Qt.Orientation.Horizontal)
        self.font_slider.setObjectName("fontSlider")
        self.font_slider.setToolTip(
            "Text size of the length labels, in points"
        )
        self.font_slider.setRange(MIN_FONT_SIZE, MAX_FONT_SIZE)
        self.font_slider.setValue(font_size)

        self.font_value = QLabel()
        self.font_value.setMinimumWidth(48)

        font_row.addWidget(self.font_slider)
        font_row.addWidget(self.font_value)

        style_layout.addLayout(font_row)

        width_row = QHBoxLayout()
        width_row.addWidget(QLabel("Line width:"))

        self.width_slider = QSlider(Qt.Orientation.Horizontal)
        self.width_slider.setObjectName("widthSlider")
        self.width_slider.setToolTip(
            "Thickness of the arrow line, in millimetres"
        )

        self.width_slider.setRange(
            int(MIN_LINE_WIDTH * 10), int(MAX_LINE_WIDTH * 10)
        )
        self.width_slider.setValue(int(round(line_width * 10)))

        self.width_value = QLabel()
        self.width_value.setMinimumWidth(48)

        width_row.addWidget(self.width_slider)
        width_row.addWidget(self.width_value)

        style_layout.addLayout(width_row)

        layout.addWidget(style_box)

        # -------------------------
        # UNITS
        # -------------------------
        units_box = QGroupBox("Units")
        units_box.setObjectName("unitsBox")

        units_layout = QHBoxLayout(units_box)
        units_layout.setSpacing(8)

        self.metric_radio = QRadioButton("Metric (m / km)")
        self.metric_radio.setObjectName("metricRadio")
        self.metric_radio.setToolTip(
            "Metres below 1 km, kilometres above"
        )

        self.imperial_radio = QRadioButton("Imperial (yd / mi)")
        self.imperial_radio.setObjectName("imperialRadio")
        self.imperial_radio.setToolTip(
            "Yards below 1 mile, miles above"
        )

        if current_units() == IMPERIAL:
            self.imperial_radio.setChecked(True)
        else:
            self.metric_radio.setChecked(True)

        units_layout.addWidget(self.metric_radio)
        units_layout.addWidget(self.imperial_radio)
        units_layout.addStretch(1)

        # Right side of the Units row, after the radio buttons.
        self.show_bearing_check = QCheckBox("Show bearing")
        self.show_bearing_check.setObjectName("showBearingCheck")
        self.show_bearing_check.setToolTip(
            "Add the forward bearing below the length on new "
            "straight-line labels"
        )
        self.show_bearing_check.setChecked(current_show_bearing())
        units_layout.addWidget(self.show_bearing_check)

        layout.addWidget(units_box)

        self.auto_snap_check = QCheckBox("Auto snap")
        self.auto_snap_check.setObjectName("autoSnapCheck")
        self.auto_snap_check.setToolTip(
            "Snap ruler points to vertices in visible layers (10 px). "
            "Hidden layers and ruler layers are ignored"
        )
        self.auto_snap_check.setChecked(current_auto_snap())
        layout.addWidget(self.auto_snap_check)

        # -------------------------
        # LAYER NAME
        # -------------------------

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Layer name:"))

        self.name_edit = QLineEdit(clean_layer_name(layer_name))
        self.name_edit.setObjectName("layerNameEdit")
        self.name_edit.setToolTip(
            "Name for new measurements: a group with this name is "
            "created under today's date, and every finished line or "
            "path becomes its own layer named after its result."
        )
        self.name_edit.setMinimumWidth(200)
        name_row.addWidget(self.name_edit, 1)

        layout.addLayout(name_row)

        close_row = QHBoxLayout()

        self.help_button = QPushButton("Help")
        self.help_button.setObjectName("helpButton")
        self.help_button.clicked.connect(self.open_help)
        close_row.addWidget(self.help_button)

        close_row.addStretch(1)

        self.close_button = QPushButton("Close")
        self.close_button.setObjectName("closeButton")
        self.close_button.clicked.connect(self.reject)
        close_row.addWidget(self.close_button)

        layout.addLayout(close_row)

        self.straight_button.clicked.connect(lambda: self.select_mode("line"))
        self.path_button.clicked.connect(lambda: self.select_mode("path"))

        self.font_slider.valueChanged.connect(self.on_font_changed)
        self.width_slider.valueChanged.connect(self.on_width_changed)

        self.metric_radio.toggled.connect(self.on_units_changed)
        self.imperial_radio.toggled.connect(self.on_units_changed)
        self.show_bearing_check.toggled.connect(
            self.on_show_bearing_changed
        )
        self.auto_snap_check.toggled.connect(self.on_auto_snap_changed)

        self.update_slider_labels()
        self.straight_button.setFocus()

    def select_mode(self, mode):
        self._selected_mode = mode
        self.accept()

    def open_help(self):
        dlg = HelpDialog(parent=self)
        dlg.exec()

    def selected_mode(self):
        return self._selected_mode

    def layer_name(self):
        """The layer name to use for measurements drawn from now on."""

        return clean_layer_name(self.name_edit.text())

    def units(self):
        """The unit system new measurements are saved in."""

        if self.imperial_radio.isChecked():
            return IMPERIAL
        return METRIC

    def on_units_changed(self, checked):
        """Remember the unit choice as soon as a radio is picked.

        Only the radio that just became checked saves, so switching
        between the two writes the new choice once.
        """

        if checked:
            save_units(self.units())

    def show_bearing(self):
        """Whether new straight-line labels should include bearing."""

        return self.show_bearing_check.isChecked()

    def on_show_bearing_changed(self, checked):
        """Remember the bearing-label choice as soon as it changes."""

        save_show_bearing(checked)

    def auto_snap(self):
        """Whether new measurements should snap to visible vertices."""

        return self.auto_snap_check.isChecked()

    def on_auto_snap_changed(self, checked):
        """Remember the auto-snap choice as soon as it changes."""

        save_auto_snap(checked)

    # ---------------------------------------------------------
    # STYLE SETTINGS
    # ---------------------------------------------------------
    def selected_style_layers(self):
        """Ruler layers the sliders restyle, from the panel selection.

        Selected Ruler layers plus the Ruler layers inside selected
        groups; empty when nothing Ruler-like is selected, in which
        case the sliders only change the default style.
        """

        layers = []
        seen = set()

        if self.iface is None:
            return layers

        tree_view = self.iface.layerTreeView()
        if tree_view is None:
            return layers

        root = QgsProject.instance().layerTreeRoot()

        if hasattr(tree_view, "selectedLayers"):
            for layer in tree_view.selectedLayers():
                if is_ruler_layer(layer) and layer.id() not in seen:
                    seen.add(layer.id())
                    layers.append(layer)

        if hasattr(tree_view, "selectedNodes"):
            for node in tree_view.selectedNodes():
                if isinstance(node, QgsLayerTreeGroup) and \
                        node is not root:
                    for layer in ruler_layers_in_group(node):
                        if layer.id() not in seen:
                            seen.add(layer.id())
                            layers.append(layer)

        return layers

    def update_slider_labels(self):
        self.font_value.setText("%d pt" % self.font_slider.value())
        self.width_value.setText(
            "%.1f mm" % (self.width_slider.value() / 10.0)
        )

    def apply_style_settings(self):
        """Apply the slider values to the dialog's target.

        With a Ruler layer or group selected the sliders restyle
        those existing lines right away - every layer keeps its own
        theme, only font size and line width change. With nothing
        selected they set the default style for new measurements.
        """

        font_size = self.font_slider.value()
        line_width = self.width_slider.value() / 10.0

        if self.style_layers:
            for layer in self.style_layers:
                theme, _font_size, _line_width = layer_style(layer)
                set_layer_style(layer, theme, font_size, line_width)
        else:
            theme, _font_size, _line_width = current_settings()
            save_settings(theme, font_size, line_width)

        if self.iface is not None and self.style_layers:
            tree_view = self.iface.layerTreeView()
            if tree_view is not None:
                for layer in self.style_layers:
                    tree_view.refreshLayerSymbology(layer.id())

    def on_font_changed(self, value):
        self.font_value.setText("%d pt" % value)
        self.apply_style_settings()

    def on_width_changed(self, value):
        self.width_value.setText("%.1f mm" % (value / 10.0))
        self.apply_style_settings()


class InteractiveRulerTool(QgsMapTool):

    def __init__(self, iface, mode="line",
                 layer_name=DEFAULT_LAYER_NAME):

        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.mode = mode
        self.layer_name = clean_layer_name(layer_name)
        self.units = current_units()
        self.show_bearing = current_show_bearing()
        self.auto_snap = current_auto_snap()

        super().__init__(self.canvas)

        self.rubberBand = QgsRubberBand(
            self.canvas,
            QgsWkbTypes.GeometryType.LineGeometry
        )

        self.update_style()


        self.start_point = None


        self.path_points = []

        self.canvas_crs = self.canvas.mapSettings().destinationCrs()

        self.layer = None
        self.layer_id = None


        self.distance = QgsDistanceArea()
        self.distance.setSourceCrs(
            self.canvas_crs if self.canvas_crs.isValid()
            else QgsCoordinateReferenceSystem("EPSG:4326"),
            QgsProject.instance().transformContext()
        )
        self.distance.setEllipsoid('WGS84')


        if self.canvas_crs_available():
            self.layer = self.create_layer()


        self.tooltip = None

        self.snapper = QgsSnappingUtils()
        config = QgsSnappingConfig()
        config.setEnabled(True)
        config.setMode(Qgis.SnappingMode.AllLayers)
        config.setTypeFlag(Qgis.SnappingType.Vertex)
        config.setUnits(Qgis.MapToolUnit.Pixels)
        config.setTolerance(SNAP_TOLERANCE_PX)
        self.snapper.setConfig(config)
        self.snapper.setMapSettings(self.canvas.mapSettings())

        self.snap_filter = RulerSnapFilter()
        self.snap_indicator = QgsSnapIndicator(self.canvas)

    # ---------------------------------------------------------
    # PROJECT CRS CHECK
    # ---------------------------------------------------------
    def canvas_crs_available(self):
        """True when the map canvas has a usable project CRS.

        Without one, canvas coordinates have no meaning and any
        measured length would be wrong, so the tool refuses to
        measure rather than silently showing a bogus distance.
        """

        return self.canvas.mapSettings().destinationCrs().isValid()

    def warn_missing_crs(self):
        """Tell the user why the ruler is not measuring."""

        message = (
            "Set a project CRS before measuring "
            "(Project > Properties > CRS)."
        )

        self.set_status(message)

        if self.iface is None:
            return

        try:
            bar = self.iface.messageBar()
        except AttributeError:
            bar = None

        if bar is not None:
            bar.pushWarning("Interactive Ruler", message)

    # ---------------------------------------------------------
    # TOOLTIP
    # ---------------------------------------------------------
    def activate(self):
        super().activate()

        if self.tooltip is None:
            self.tooltip = RulerTooltip(self.canvas)
            self.canvas.viewport().installEventFilter(self)

        if self.canvas_crs_available():
            self.set_status(self.status_hint())
        else:
            self.warn_missing_crs()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Leave:
            self.hide_tooltip()

        return super().eventFilter(obj, event)

    def show_tooltip(self, text, canvas_pos):
        if self.tooltip is not None:
            self.tooltip.show_text(text, canvas_pos)

    def hide_tooltip(self):
        if self.tooltip is not None:
            self.tooltip.hide_tooltip()

    def status_hint(self):
        if self.mode == "path":
            return (
                "Click to add points; right-click or double-click "
                "to finish"
            )

        return "Drag to measure a straight line"

    # ---------------------------------------------------------
    # AUTO SNAP
    # ---------------------------------------------------------
    def clear_snap_indicator(self):
        self.snap_indicator.setMatch(QgsPointLocator.Match())

    def snapped_point(self, event):
        """Map point under the cursor, snapped to a visible vertex.

        The filter rejects hidden layers and this plugin's own ruler
        layers. Without a match the raw cursor position is used. When
        auto-snap is off, the raw cursor position is returned and the
        snap indicator is cleared.
        """

        canvas_pos = event.pos()

        if not getattr(self, "auto_snap", DEFAULT_AUTO_SNAP):
            self.clear_snap_indicator()
            return self.toMapCoordinates(canvas_pos)

        try:
            self.snapper.setMapSettings(self.canvas.mapSettings())
            match = self.snapper.snapToMap(canvas_pos, self.snap_filter)
        except Exception:
            match = QgsPointLocator.Match()

        self.snap_indicator.setMatch(match)

        if match.isValid():
            return QgsPointXY(match.point())

        return self.toMapCoordinates(canvas_pos)

    def distance_label(self, dist_m):
        return "Length: %s" % self.format_length(dist_m)

    def azimuth_value(self, start_point, end_point):
        """Forward bearing in degrees, clockwise from north."""

        if hasattr(self.distance, "bearing"):

            azimuth = math.degrees(
                self.distance.bearing(start_point, end_point)
            ) % 360.0
        else:

            dx = end_point.x() - start_point.x()
            dy = end_point.y() - start_point.y()
            azimuth = math.degrees(math.atan2(dx, dy)) % 360.0

        return azimuth

    def azimuth_label(self, start_point, end_point):
        return "Bearing: %.1f\u00b0" % self.azimuth_value(
            start_point, end_point
        )

    # ---------------------------------------------------------
    # CREATE GROUP + SCRATCH LAYER
    # ---------------------------------------------------------
    def ensure_group(self):
        """The '<name>' group inside today's date group.

        All measurements sharing the dialog name live together in
        this group (10-Nov-2026 > SITE A).
        """

        root = QgsProject.instance().layerTreeRoot()

        day_name = QDate.currentDate().toString("dd-MMM-yyyy")

        day = root.findGroup(day_name)
        if day is None:
            day = root.insertGroup(0, day_name)

        group = day.findGroup(self.layer_name)
        if group is None:
            group = day.addGroup(self.layer_name)

        return group

    def current_layer(self):
        """The pending layer from the project, or None when gone.

        Reading it back by id also replaces a stale Python wrapper
        after the layer was deleted and re-created.
        """

        if self.layer_id is None:
            return None

        try:
            layer = QgsProject.instance().mapLayer(self.layer_id)
        except RuntimeError:
            layer = None

        self.layer = layer
        return layer

    def layer_available(self):
        """True while the pending layer still exists in the project.

        The pending layer can be deleted from outside the plugin -
        removed in the Layers panel, or the project closed - while the
        tool is still active. The Python wrapper then points at a dead
        C++ object, so every access has to be guarded by the id.
        """

        return self.current_layer() is not None

    def create_layer(self, name=None, crs=None):
        project = QgsProject.instance()

        group = self.ensure_group()

        if name is None:

            name = unique_layer_name(self.layer_name)

        layer_crs = crs if crs is not None and crs.isValid() \
            else self.canvas_crs
        crs_id = layer_crs.authid() or "EPSG:4326"

        layer = QgsVectorLayer(
            "LineString?crs=" + crs_id,
            name,
            "memory"
        )


        layer.setCustomProperty(RULER_LAYER_PROPERTY, True)

        pr = layer.dataProvider()

        fields = [QgsField("Length", QVariant.String)]

        # Path layers and lines drawn with Show bearing unchecked keep
        # the one-line label. Only opted-in straight measurements store
        # the bearing used by the two-line label.
        if self.mode != "path" and self.show_bearing:
            fields.append(QgsField("Bearing", QVariant.Double))

        pr.addAttributes(fields)

        layer.updateFields()

        project.addMapLayer(layer, False)
        group.insertLayer(0, layer)

        self.apply_style(layer)


        self.layer_id = layer.id()

        return layer

    # ---------------------------------------------------------
    # STYLE
    # ---------------------------------------------------------
    def apply_style(self, layer):
        """Stamp the current default style on *layer* and apply it."""

        set_layer_style(layer, *current_settings())

        layer.reload()

        QgsProject.instance().layerTreeRoot().findLayer(
            layer.id()
        ).setItemVisibilityChecked(True)

        self.iface.layerTreeView().refreshLayerSymbology(layer.id())

        self.canvas.refreshAllLayers()

    def ask_measurement_theme(self, layer):
        """Ask for a finished measurement's theme and style it.

        The popup opens on the theme used last time, so drawing many
        same-coloured lines is just Enter-Enter-Enter. The answer is
        saved for the next popup.
        """

        last_theme, font_size, line_width = current_settings()

        popup = ThemePopup(last_theme, self.iface.mainWindow())
        popup.exec()

        theme = popup.theme()

        save_settings(theme, font_size, line_width)
        set_layer_style(layer, theme, font_size, line_width)

        tree_view = self.iface.layerTreeView()
        if tree_view is not None:
            tree_view.refreshLayerSymbology(layer.id())

        self.update_style()

    def update_style(self):
        """Refresh the rubber band preview from the current settings."""
        if not self.rubberBand:
            return

        _theme, _font_size, line_width = current_settings()

        self.rubberBand.setColor(RUBBER_BAND_COLOR)

        self.rubberBand.setWidth(max(2, int(round(line_width))))

    # ---------------------------------------------------------
    # COORDINATE / DISPLAY HELPERS
    # ---------------------------------------------------------
    def ensure_layer_crs(self):
        """Keep the active ruler layer in the canvas' current CRS.

        A project can change CRS while QGIS is open. In that case start a
        fresh ruler layer in the new CRS instead of misplacing new geometry
        in the old one. Previously saved lines remain untouched.
        """
        canvas_crs = self.canvas.mapSettings().destinationCrs()

        if not canvas_crs.isValid():
            self.warn_missing_crs()
            return False

        if self.layer_available() and \
                self.layer.crs() == canvas_crs:
            return True

        self.canvas_crs = canvas_crs
        self.layer = self.create_layer(crs=canvas_crs)
        self.distance.setSourceCrs(
            self.layer.crs(),
            QgsProject.instance().transformContext()
        )
        self.distance.setEllipsoid('WGS84')
        return True

    def to_layer_point(self, point):

        canvas_crs = self.canvas.mapSettings().destinationCrs()
        layer_crs = self.layer.crs()

        if canvas_crs.isValid() and layer_crs.isValid() \
                and canvas_crs != layer_crs:

            transform = QgsCoordinateTransform(
                canvas_crs,
                layer_crs,
                QgsProject.instance()
            )

            return transform.transform(QgsPointXY(point))

        return QgsPointXY(point)

    def format_length(self, dist_m):
        return format_distance(dist_m, self.units)

    def set_status(self, message):
        self.iface.mainWindow().statusBar().showMessage(message)

    def reset_rubber_band(self):
        if self.rubberBand:
            self.rubberBand.reset(QgsWkbTypes.GeometryType.LineGeometry)

    def draw_rubber_band(self, points):
        self.reset_rubber_band()
        for point in points:
            self.rubberBand.addPoint(QgsPointXY(point))

    def measure_layer_path(self, layer_points):
        total = 0.0
        for index in range(1, len(layer_points)):
            total += self.distance.measureLine(
                layer_points[index - 1],
                layer_points[index]
            )
        return total

    def measure_canvas_path(self, canvas_points):
        return self.measure_layer_path([
            self.to_layer_point(point) for point in canvas_points
        ])

    def pending_layer_in_name_group(self):
        """True when the empty pending layer matches the dialog name.

        The layer is created when the tool starts, but the name in
        the dialog can change while it is open. Used to move the
        pending layer into the group of the current name.
        """

        if not self.layer_available():
            return False

        root = QgsProject.instance().layerTreeRoot()

        node = root.findLayer(self.layer.id())
        if node is None:
            return False

        parent = node.parent()
        return parent is not None and \
            parent.name() == clean_layer_name(self.layer_name)

    def add_ruler_feature(self, layer_points, dist_m):
        if len(layer_points) < 2:
            return

        if not self.canvas_crs_available():
            self.warn_missing_crs()
            return

        if not self.layer_available():

            self.layer = self.create_layer()
            self.distance.setSourceCrs(
                self.layer.crs(),
                QgsProject.instance().transformContext()
            )
            self.distance.setEllipsoid('WGS84')

        if self.layer.featureCount() > 0 or \
                not self.pending_layer_in_name_group():

            current_crs = self.layer.crs()

            if self.layer.featureCount() == 0:
                self.remove_empty_scratch_layer()

            self.layer = self.create_layer(crs=current_crs)
            self.distance.setSourceCrs(
                self.layer.crs(),
                QgsProject.instance().transformContext()
            )
            self.distance.setEllipsoid('WGS84')

        self.layer.setName(unique_layer_name(
            "%s %s" % (self.layer_name, self.format_length(dist_m))
        ))

        # The checkbox can be toggled while a tool is already active.
        # Add the field late if that tool's pending layer was made with
        # bearing switched off.
        if self.mode != "path" and self.show_bearing:
            if self.layer.fields().indexOf("Bearing") < 0:
                self.layer.dataProvider().addAttributes([
                    QgsField("Bearing", QVariant.Double)
                ])
                self.layer.updateFields()

        feat = QgsFeature(self.layer.fields())

        feat.setGeometry(
            QgsGeometry.fromPolylineXY(layer_points)
        )

        feat["Length"] = self.format_length(dist_m)

        if self.mode != "path" and self.show_bearing:
            feat["Bearing"] = self.azimuth_value(
                layer_points[0], layer_points[-1]
            )

        self.layer.dataProvider().addFeature(feat)

        self.layer.updateExtents()

        self.layer.setLabelsEnabled(True)

        self.ask_measurement_theme(self.layer)

        self.layer.triggerRepaint()

        self.canvas.refreshAllLayers()

    def clear_measurement(self):
        self.start_point = None
        self.path_points = []
        self.hide_tooltip()
        self.clear_snap_indicator()
        self.reset_rubber_band()
        self.set_status(self.status_hint())

    # ---------------------------------------------------------
    # PATH MODE HELPERS
    # ---------------------------------------------------------
    def add_path_point(self, point, canvas_pos=None):

        if not self.canvas_crs_available():
            self.warn_missing_crs()
            return


        canvas_crs = self.canvas.mapSettings().destinationCrs()
        if self.path_points and (
                not self.layer_available()
                or canvas_crs != self.layer.crs()):
            self.clear_measurement()

        if not self.path_points and not self.ensure_layer_crs():
            return

        point = QgsPointXY(point)

        if self.path_points and self.path_points[-1] == point:
            return

        self.path_points.append(point)

        self.draw_rubber_band(self.path_points)

        if len(self.path_points) >= 2 and canvas_pos is not None:
            dist_m = self.measure_canvas_path(self.path_points)
            self.show_tooltip(self.distance_label(dist_m), canvas_pos)
        else:
            self.hide_tooltip()

        self.canvas.refresh()

    def update_path_preview(self, end_point, canvas_pos):
        if not self.path_points:
            self.hide_tooltip()
            return

        preview = self.path_points + [QgsPointXY(end_point)]

        self.draw_rubber_band(preview)

        dist_m = self.measure_canvas_path(preview)
        self.show_tooltip(self.distance_label(dist_m), canvas_pos)

        self.canvas.refresh()

    def finish_path(self):
        self.hide_tooltip()

        if len(self.path_points) < 2:
            self.clear_measurement()
            return

        layer_points = [
            self.to_layer_point(point) for point in self.path_points
        ]

        dist_m = self.measure_layer_path(layer_points)

        self.add_ruler_feature(layer_points, dist_m)

        self.clear_measurement()

    # ---------------------------------------------------------
    # MOUSE PRESS
    # ---------------------------------------------------------
    def canvasPressEvent(self, event):

        if not self.canvas_crs_available():
            self.warn_missing_crs()
            self.clear_snap_indicator()
            return

        if event.button() == Qt.MouseButton.LeftButton:

            if self.mode == "path":
                self.add_path_point(
                    self.snapped_point(event), event.pos()
                )
                return

            self.ensure_layer_crs()

            self.start_point = self.snapped_point(event)


            self.reset_rubber_band()

        elif event.button() == Qt.MouseButton.RightButton:

            if self.mode == "path" and len(self.path_points) >= 2:
                self.finish_path()
                return

            self.clear_measurement()

    # ---------------------------------------------------------
    # LIVE DRAGGING / PATH PREVIEW
    # ---------------------------------------------------------
    def canvasMoveEvent(self, event):

        if not self.canvas_crs_available():
            self.hide_tooltip()
            self.clear_snap_indicator()
            return

        if self.mode == "path":
            if self.path_points:
                self.update_path_preview(
                    self.snapped_point(event), event.pos()
                )
            else:
                # Show the snap marker (and keep its state fresh) even
                # before the first point is placed.
                self.snapped_point(event)
                self.hide_tooltip()
            return

        if not self.start_point:
            # Hover-only feedback: update the snap marker but don't draw
            # a measurement balloon until dragging starts.
            self.snapped_point(event)
            self.hide_tooltip()
            return

        end_point = self.snapped_point(event)

        start_layer = self.to_layer_point(self.start_point)
        end_layer = self.to_layer_point(end_point)


        self.draw_rubber_band([self.start_point, end_point])


        dist_m = self.distance.measureLine(start_layer, end_layer)


        if dist_m > 0:
            text = "%s\n%s" % (
                self.azimuth_label(start_layer, end_layer),
                self.distance_label(dist_m)
            )
        else:
            text = self.distance_label(dist_m)

        self.show_tooltip(text, event.pos())

        self.canvas.refresh()

    # ---------------------------------------------------------
    # FINISH STRAIGHT LINE / PATH CLICK
    # ---------------------------------------------------------
    def canvasReleaseEvent(self, event):

        if not self.canvas_crs_available():
            self.hide_tooltip()
            self.clear_snap_indicator()
            return

        if self.mode == "path":
            return

        if event.button() != Qt.MouseButton.LeftButton:
            return

        self.hide_tooltip()

        if not self.start_point:
            return

        end_point = self.snapped_point(event)

        start_layer = self.to_layer_point(self.start_point)
        end_layer = self.to_layer_point(end_point)

        dist_m = self.distance.measureLine(
            start_layer,
            end_layer
        )

        self.add_ruler_feature([start_layer, end_layer], dist_m)

        self.clear_measurement()

    def canvasDoubleClickEvent(self, event):
        if self.mode == "path":
            self.finish_path()
            return

        super().canvasDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.clear_measurement()
            return

        super().keyPressEvent(event)

    def deactivate(self):
        self.clear_measurement()
        self.set_status("")

        if self.tooltip is not None:
            self.canvas.viewport().removeEventFilter(self)
            self.tooltip.deleteLater()
            self.tooltip = None


        self.remove_empty_scratch_layer()

        super().deactivate()

    def remove_empty_scratch_layer(self):

        layer_id = self.layer_id
        self.layer = None
        self.layer_id = None

        if layer_id is None:
            return

        project = QgsProject.instance()


        layer = project.mapLayer(layer_id)
        if layer is not None:
            try:
                if layer.featureCount() > 0:
                    self.layer = layer
                    self.layer_id = layer_id
                    return
            except RuntimeError:
                pass

        root = project.layerTreeRoot()

        node = root.findLayer(layer_id)
        parent = node.parent() if node is not None else None

        if node is not None and parent is not None:
            parent.removeChildNode(node)

        project.removeMapLayer(layer_id)


        if parent is None:
            day_name = QDate.currentDate().toString("dd-MMM-yyyy")
            day = root.findGroup(day_name)
            if day is not None:
                parent = day.findGroup(self.layer_name)


        group = parent
        while group is not None and group is not root and \
                isinstance(group, QgsLayerTreeGroup) and \
                not group.children():
            grand = group.parent()
            if grand is None:
                break
            grand.removeChildNode(group)
            group = grand


# ---------------------------------------------------------
# MAIN PLUGIN
# ---------------------------------------------------------
class InteractiveRulerPlugin:

    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.tool = None
        self.layer_name = clean_layer_name(QgsSettings().value(
            LAYER_NAME_SETTINGS_KEY, DEFAULT_LAYER_NAME, type=str
        ))

    def plugin_icon(self):
        """The bundled SVG icon, as a QIcon."""

        import os

        icon_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), PLUGIN_ICON
        )

        if os.path.exists(icon_path):
            return QIcon(icon_path)

        return QIcon()

    def initGui(self):

        self.action = QAction(self.plugin_icon(), "I-Ruler",
                              self.iface.mainWindow())
        self.action.setToolTip("Open the Interactive Ruler dialog")
        self.action.triggered.connect(self.open_dialog)

        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu("&Interactive Ruler", self.action)

    def unload(self):

        if self.action:
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginMenu("&Interactive Ruler", self.action)

    def create_dialog(self):
        return RulerDialog(
            self.layer_name, self.iface.mainWindow(), self.iface
        )

    def save_layer_name(self):
        QgsSettings().setValue(LAYER_NAME_SETTINGS_KEY, self.layer_name)

    def open_dialog(self):
        dialog = self.create_dialog()
        result = dialog.exec()

        self.layer_name = dialog.layer_name()
        self.save_layer_name()


        if self.tool is not None:
            self.tool.update_style()
            self.tool.layer_name = self.layer_name
            self.tool.units = dialog.units()
            self.tool.show_bearing = dialog.show_bearing()
            self.tool.auto_snap = dialog.auto_snap()
            if not self.tool.auto_snap:
                self.tool.clear_snap_indicator()

        if result != QDialog.DialogCode.Accepted:
            return

        mode = dialog.selected_mode()
        if mode == "path":
            self.activate_path_tool()
        elif mode == "line":
            self.activate_tool()

    def activate_tool(self):
        self.tool = InteractiveRulerTool(
            self.iface, mode="line", layer_name=self.layer_name
        )
        self.iface.mapCanvas().setMapTool(self.tool)

    def activate_path_tool(self):
        self.tool = InteractiveRulerTool(
            self.iface, mode="path", layer_name=self.layer_name
        )
        self.iface.mapCanvas().setMapTool(self.tool)
