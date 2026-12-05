import sys
import logging
import gc
import os
import json

from PyQt5.QtWidgets import (
    QApplication, QWidget, QMainWindow, QVBoxLayout, QSplitter, QSizePolicy,
    QTabWidget, QTabBar
)
from PyQt5.QtCore import Qt, QTimer, QPoint, QPointF, QSize, QRect, QSettings, QObject, QEvent, qVersion
from PyQt5.QtGui import QPainter, QColor, QWindow, QMouseEvent

from acadia_gui.gui.instrument_parameter_view import load_colors
from acadia_gui.gui import (LogViewer, InstrumentParamsViewer, YamlViewer,
                            FolderTreeWidget, is_datafolder,
                            AppMenuBar, KwargsJsonViewer, GuiLogWindow, GuiLogHandler)
from acadia_gui.gui.center_view import CenterView
from acadia_gui import THEME_PATH
from acadia_gui.utils import set_qt_scaling, load_user_config, get_qt_scaling, update_user_config
from acadia_gui.icons import ICON_PATH, set_icon_color, icon_color_for_theme
from acadia_gui.safety import install_excepthook

logger = logging.getLogger(__name__)


def force_garbage_collect():
    collected = gc.collect()


class HighlightTabBar(QTabBar):
    """Tab bar that paints chosen tabs on a highlight background (e.g. a tab that is busy).
    Drawn here because a theme stylesheet styles all tabs alike."""
    def __init__(self):
        super().__init__()
        self._color = QColor()
        self._text_color = QColor()
        self._base = None
        self._highlighted = set()

    def set_colors(self, color, text_color, base=None):
        """`color` may be see-through; it is then painted over `base` (the panel color)."""
        self._color, self._text_color = QColor(color), QColor(text_color)
        self._base = QColor(base) if base else None
        self.update()

    def set_highlighted(self, index, on):
        (self._highlighted.add if on else self._highlighted.discard)(index)
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._highlighted:
            return
        painter = QPainter(self)
        for index in self._highlighted:
            if 0 <= index < self.count():
                rect = self.tabRect(index).adjusted(1, 1, -1, 0)
                if self._base is not None:
                    painter.fillRect(rect, self._base)
                painter.fillRect(rect, self._color)
                painter.setPen(self._text_color)
                painter.drawText(rect, Qt.AlignCenter, self.tabText(index))
        painter.end()


class RightPanelTabs(QTabWidget):
    def __init__(self, client_station=None):
        super().__init__()
        self.setTabBar(HighlightTabBar())
        self.config_yaml_tab = YamlViewer()
        self.instruments_tab = InstrumentParamsViewer(client_station)
        self.log_tab = LogViewer()
        self.kwargs_json_tab = KwargsJsonViewer()

        self.addTab(self.config_yaml_tab, "Config YAMLs")
        self.addTab(self.kwargs_json_tab, "Kwargs")
        self.addTab(self.instruments_tab, "Instruments")
        self.addTab(self.log_tab, "Logs")
        # the Instruments tab is highlighted while parameters are loading
        self.instruments_tab.loading_changed.connect(
            lambda loading: self.tabBar().set_highlighted(self.indexOf(self.instruments_tab), loading))

    def set_theme(self, theme_name):
        colors = load_colors(theme_name)
        self.tabBar().set_colors(colors["loading"], colors["loading_text"], colors["pane"])
        self.instruments_tab.set_theme(theme_name)

    def update_content(self, folder_path):
        self.instruments_tab.load_json(folder_path)
        self.config_yaml_tab.load_yaml_files(folder_path)
        self.log_tab.load_logs(folder_path)
        self.kwargs_json_tab.load_json(folder_path)

    def clear(self):
        self.instruments_tab.clear()
        self.config_yaml_tab.clear()
        self.kwargs_json_tab.clear()
        self.log_tab.clear()


def _anchor_to_screen(window):
    """Make Qt assume `window` sits at the top-left corner of the screen it is on (Wayland only).

    A Wayland client is never told where its windows are; the compositor only says which
    screen a window is on. Qt keeps assuming a position (the origin, or one restored from saved
    settings) and fits dropdown lists and menus onto the screen from that assumed position. When
    the assumed position is not on the window's screen, e.g. the origin with two monitors whose
    layout does not start at (0, 0), every list is shifted by the screen offset, off the screen.
    The popup is placed relative to its window, so any assumed position on the right screen works.
    """
    screen = window.screen()
    if screen is not None:
        window.move(screen.geometry().topLeft())


def _popup_to_parent_screen(popup):
    """Put a popup on the screen of the window it belongs to, before it is mapped.

    A dropdown list's popup window is created the first time it opens and keeps that screen;
    menus are re-assigned when they open, dropdown lists are not. After the browser is moved to
    another monitor, Qt converts the list's position with the old screen's scale (GUI scale != 1),
    so the list is placed far off and closes at once. The geometry is set again after the screen
    change so that it is converted with the right screen.
    """
    parent = popup.parentWidget()
    handle = popup.windowHandle()
    target = parent.window().windowHandle().screen() if parent is not None and parent.window().windowHandle() else None
    if handle is not None and target is not None and handle.screen() is not target:
        geometry = handle.geometry()
        handle.setScreen(target)
        handle.setGeometry(geometry)


class WaylandWindowAnchor(QObject):
    """Application-wide: anchor every top-level window (browser, log window, dialogs) to its
    screen when it is shown and again when the compositor moves it to another screen; keep
    every popup on its window's screen."""

    def eventFilter(self, obj, event):
        if event.type() != QEvent.Show or not isinstance(obj, QWidget) or not obj.isWindow():
            return False
        if obj.windowType() == Qt.Popup:
            _popup_to_parent_screen(obj)
        elif obj.windowType() != Qt.ToolTip:
            _anchor_to_screen(obj)
            handle = obj.windowHandle()
            if handle is not None and not handle.property("_acadia_anchored"):
                handle.setProperty("_acadia_anchored", True)
                handle.screenChanged.connect(lambda _screen, w=obj: _anchor_to_screen(w))
        return False


def install_wayland_window_anchor(app):
    if QApplication.platformName().startswith("wayland") and not hasattr(app, "_acadia_window_anchor"):
        app._acadia_window_anchor = WaylandWindowAnchor(app)
        app.installEventFilter(app._acadia_window_anchor)


class WaylandPopupPointerFix(QObject):
    """Correct the screen position of pointer events on popups (dropdown lists, menus) on
    Wayland with a GUI scale (QT_SCALE_FACTOR) != 1, in Qt < 6.4.

    Qt bug QTBUG-105869 / QTBUG-94783 (fixed in Qt 6.4): Qt gets the pointer's position inside
    a popup right but its screen position wrong (off by the popup's offset from its window
    x (1 - 1/scale)), and the widgets in a popup locate the pointer from the screen position. A
    dropdown then closes on the click that opened it, or a click picks the wrong item. Here each
    such event is re-sent with the screen position = popup position + position inside it.
    """
    MOUSE = (QEvent.MouseMove, QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick)

    def __init__(self, parent):
        super().__init__(parent)
        self.resending = False

    def eventFilter(self, obj, event):
        if (self.resending or event.type() not in self.MOUSE or not isinstance(obj, QWindow)
                or obj.type() != Qt.Popup):
            return False
        screen_pos = QPointF(obj.position()) + event.localPos()
        if (screen_pos - event.screenPos()).manhattanLength() < 0.5:
            return False
        fixed = QMouseEvent(event.type(), event.localPos(), event.windowPos(), screen_pos,
                            event.button(), event.buttons(), event.modifiers())
        fixed.setTimestamp(event.timestamp())
        self.resending = True
        try:
            QApplication.sendEvent(obj, fixed)
        finally:
            self.resending = False
        return True


def install_wayland_popup_pointer_fix(app):
    """Only where the Qt bug exists: Wayland, GUI scale != 1, Qt older than 6.4."""
    scale = get_qt_scaling()
    qt = tuple(int(part) for part in qVersion().split(".")[:2])
    if (QApplication.platformName().startswith("wayland") and abs(scale - 1.0) > 1e-6 and qt < (6, 4)
            and not hasattr(app, "_acadia_popup_pointer_fix")):
        app._acadia_popup_pointer_fix = WaylandPopupPointerFix(app)
        app.installEventFilter(app._acadia_popup_pointer_fix)


class DataBrowser(QMainWindow):
    def __init__(self, root_path: str, client_station=None, theme: str = None, logging_level=logging.DEBUG):
        """
        Main data browser gui layout

        :param root_path: Path to the root data folder.
        :param client_station: Optional. A `instrumentserver.ClientStation` instance used to restore instrument
            states from previously saved configurations in the data browser GUI.
        :param theme: Name of the stylesheet theme to apply. Should correspond to a css file in `acadia_gui/themes`.
        :param logging_level: Logging level for the global logger. It is recommended to set this to the lowest
            level (e.g., DEBUG) and use log handlers within the GUI to filter messages as needed.
        """

        super().__init__()
        install_excepthook()     # an error in one handler must not abort the whole browser
        install_wayland_window_anchor(QApplication.instance())
        install_wayland_popup_pointer_fix(QApplication.instance())
        self.setWindowTitle("Data Browser")
        self.resize(1600, 1000)

        # Resolve the theme up front so widget icons are recolored as they're
        # built (get_icon reads the active icon color at construction time).
        if theme is None:
            theme = load_user_config().get("theme") or "default"
        set_icon_color(icon_color_for_theme(theme))

        # --- Menu Bar ---
        self.menu_bar = AppMenuBar(parent=self, apply_theme_callback=self.apply_theme)
        self.setMenuBar(self.menu_bar)
        self.menu_bar.instrument_tracker_requested.connect(self.open_instrument_tracker)
        self.instrument_tracker = None
        # Memory from the previous folder is collected 3 s after the last folder opened, not
        # inside the open itself (a full gc.collect() is ~25 ms per click, more with a larger heap)
        # and only once when folders are opened in quick succession (arrow-key skimming).
        self._gc_timer = QTimer(self)
        self._gc_timer.setSingleShot(True)
        self._gc_timer.setInterval(3000)
        self._gc_timer.timeout.connect(force_garbage_collect)
        self.theme_name = None

        # --- Main GUI components ---
        self.folder_tree = FolderTreeWidget(root_path, self.on_folder_selected)
        self.center_view = CenterView()
        self.center_view.live.live_plot.open_step.connect(self.folder_tree.set_task_step)
        self._pending_open = None           # (folder, task id) waiting to be opened
        self.right_tabs = RightPanelTabs(client_station)
        self.right_tabs.instruments_tab.go_to_runtime.connect(self.go_to_folder)

        # --- Right column: image + params ---
        self.right_splitter = QSplitter(Qt.Horizontal)
        self.right_splitter.addWidget(self.center_view)
        self.right_splitter.addWidget(self.right_tabs)
        # size debugging
        # self.center_view.setStyleSheet("border: 2px solid red;")
        # self.right_tabs.setStyleSheet("border: 2px solid green;")
        # self.right_splitter.setStyleSheet("border: 2px dashed blue;")

        # --- Top-level splitter: tree | main view ---
        self.main_splitter = QSplitter(Qt.Horizontal)
        self.main_splitter.addWidget(self.folder_tree)
        self.main_splitter.addWidget(self.right_splitter)

        # ---- log window ------------
        self.log_window = GuiLogWindow(self)
        self.log_window.setVisible(False)
        handler = GuiLogHandler(self.log_window)
        self.log_window.set_handler(handler)  # Link back to allow filter updates
        handler.setLevel(logging.DEBUG)
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging_level)

        # --- Main layout ---
        self.outer_splitter = QSplitter(Qt.Vertical)
        self.outer_splitter.addWidget(self.main_splitter)
        self.outer_splitter.addWidget(self.log_window)

        central_widget = QWidget()
        central_layout = QVBoxLayout(central_widget)
        central_layout.addWidget(self.outer_splitter)
        central_widget.setLayout(central_layout)
        self.setCentralWidget(central_widget)

        self.apply_theme(theme)

        # --- Center window on leftmost screen ---
        self.load_ui_settings()
        # self.center_on_left_screen()

    def center_on_left_screen(self):
        screens = QApplication.screens()
        left_screen = min(screens, key=lambda s: s.geometry().x())
        geometry = left_screen.availableGeometry()

        x = geometry.x() + (geometry.width() - self.width()) // 2
        y = geometry.y() + (geometry.height() - self.height()) // 2
        self.move(x, y)

    def on_folder_selected(self, folder_path):
        """Open a folder as a task of the folder tree (status row, busy cursor). Opening runs on
        the GUI thread, which keeps the row's timer from firing, so the row is drawn first when
        the run's data will be processed, and not at all for other folders, which open quickly.
        The folder opens on the next pass of the event loop; a later click before that replaces
        it."""
        name = os.path.basename(os.path.normpath(folder_path))
        processing = self.center_view.will_process(folder_path, is_datafolder(folder_path))
        task_id = self.folder_tree.begin_task("open", f"Opening {name}",
                                              show_after_ms=0 if processing else None)
        self.folder_tree.draw_task_row()
        self._pending_open = (folder_path, task_id)
        QTimer.singleShot(0, self._open_pending_folder)

    def open_instrument_tracker(self):
        """Show the instrument tracker for the current root (a new one if the root changed)."""
        from acadia_gui.gui.instrument_tracker import InstrumentTrackerWindow
        root = self.folder_tree.root_path
        tracker = self.instrument_tracker
        if tracker is None or tracker.root != root or not tracker.isVisible():
            if tracker is not None:
                tracker.close()
            tracker = self.instrument_tracker = InstrumentTrackerWindow(root, self.go_to_folder, self)
            tracker.set_theme(self.theme_name or "default")
            tracker.start_tracking()
        tracker.show()
        tracker.raise_()
        tracker.activateWindow()

    def go_to_folder(self, folder_path):
        if not self.folder_tree.focus_path(folder_path):
            logger.warning(f"Folder not found in the folder tree: {folder_path}")

    def _open_pending_folder(self):
        if self._pending_open is None:
            return
        folder_path, task_id = self._pending_open
        self._pending_open = None
        if not self.folder_tree.task_is_current(task_id):
            return
        try:
            self._open_folder(folder_path)
        finally:
            self.folder_tree.end_task(task_id)

    def _open_folder(self, folder_path):
        self.center_view.clear()
        self.right_tabs.clear()

        if is_datafolder(folder_path):
            self._gc_timer.start()
            self.center_view.load_images(folder_path)
            self.right_tabs.update_content(folder_path)
        else:
            # Not an Acadia data folder, but still render any pictures it
            # contains so plain image folders are browsable in the plot view.
            self.center_view.load_images(folder_path, is_data_folder=False)

    def apply_theme(self, theme_name):
        self.theme_name = theme_name
        try:
            theme_path = THEME_PATH / theme_name
            if theme_path.suffix != '.css':
                theme_path = theme_path.with_suffix('.css')
            with open(theme_path, "r") as f:
                qss = f.read()
                # Replace placeholder with an absolute path to your icon folder
                qss = qss.replace("__ICON_PATH__", ICON_PATH)
                # Apply at the application level so the stylesheet also reaches
                # top-level popup windows (e.g. QComboBox dropdown containers),
                # which do not inherit a stylesheet set on an ancestor widget.
                app = QApplication.instance()
                if app is not None:
                    app.setStyleSheet(qss)
                else:
                    self.setStyleSheet(qss)
        except Exception as e:
            logger.error(f"Failed to apply theme {theme_name}: {e}")

        # recolor `currentColor` icons for the new theme and refresh those already
        # shown (the plot toolbar icons are refreshed via set_theme below)
        set_icon_color(icon_color_for_theme(theme_name))
        self.menu_bar.reload_icons()
        self.folder_tree.reload_icons()

        # forward to central matplotlib plot
        self.center_view.set_theme(theme_name)
        self.right_tabs.set_theme(theme_name)
        if self.instrument_tracker is not None:
            self.instrument_tracker.set_theme(theme_name)

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self.adjust_splitter_sizes)

    def adjust_splitter_sizes(self):
        folder_width = 250
        right_main_width = self.width() - folder_width

        self.main_splitter.setSizes([folder_width, right_main_width])
        self.right_splitter.setSizes([int(0.7 * right_main_width), int(0.3 * right_main_width)])
        self.outer_splitter.setSizes([int(self.height() * 0.8), int(self.height() * 0.2)])

    def _ensure_on_screen(self):
        """If the saved geometry is off-screen (monitor unplugged etc), recenter."""
        frame = self.frameGeometry()          # QRect in global coords
        screens = QApplication.screens()
        if not screens:
            return
        # If the window’s top-left isn’t contained in any screen, recenter.
        top_left = frame.topLeft()
        on_any = any(scr.geometry().contains(top_left) for scr in screens)
        if not on_any:
            self.center_on_left_screen()

    def load_ui_settings(self):
        s = QSettings("acadia", "DataBrowser")
        # --- window frame ---
        geo = s.value("main/geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        else:
            self.center_on_left_screen()

        # Decide whether to end up maximized: explicit flag if present, else
        # infer from the (possibly legacy) restored geometry blob.
        if s.contains("main/maximized"):
            want_maximized = s.value("main/maximized", type=bool)
        else:
            want_maximized = self.isMaximized()

        # Starting out maximized on the *initial* Wayland surface map makes Qt
        # commit a normal-size buffer that mismatches the compositor's maximized
        # size -> fatal xdg_surface protocol error. Show normal first, then
        # re-maximize once the surface is mapped (a normal maximize transition,
        # which Wayland handles fine). Harmless on X11/Windows.
        self.setWindowState(self.windowState() & ~Qt.WindowMaximized)
        if want_maximized:
            QTimer.singleShot(0, self.showMaximized)

        state = s.value("main/windowState")
        if state is not None:
            self.restoreState(state)

        # --- splitters ---
        outer = s.value("splitters/outer")
        if outer is not None:
            self.outer_splitter.restoreState(outer)

        main = s.value("splitters/main")
        if main is not None:
            self.main_splitter.restoreState(main)

        right = s.value("splitters/right")
        if right is not None:
            self.right_splitter.restoreState(right)

        # --- centre view mode (Live / Sequence) ---
        mode = s.value("center/mode")
        if mode is not None:
            self.center_view.set_mode(int(mode))

        # restoreState() restores each pane's individual collapsible flag from
        # whatever was saved previously (which overrides childrenCollapsible),
        # so re-assert non-collapsible per pane here rather than at construction.
        for splitter in (self.main_splitter, self.right_splitter):
            splitter.setChildrenCollapsible(False)
            for i in range(splitter.count()):
                splitter.setCollapsible(i, False)

        # --- log window ---
        log_geo = s.value("log/geometry")
        if log_geo is not None:
            self.log_window.restoreGeometry(log_geo)
        visible = s.value("log/visible")
        if visible is not None:
            is_visible = visible == "true" or visible is True
            self.log_window.setVisible(is_visible)
            self.menu_bar.show_log_action.setChecked(is_visible)

        # Ensure the window is actually on a connected screen (skip when
        # maximized; the compositor controls placement on Wayland)
        if not want_maximized:
            self._ensure_on_screen()
        if QApplication.platformName().startswith("wayland"):
            for window in (self, self.log_window):
                _anchor_to_screen(window)   # drop a restored position; re-anchored when shown

    def save_ui_settings(self):
        s = QSettings("acadia", "DataBrowser")
        s.setValue("main/geometry", self.saveGeometry())
        s.setValue("main/windowState", self.saveState())
        s.setValue("main/maximized", self.isMaximized())

        s.setValue("splitters/outer", self.outer_splitter.saveState())
        s.setValue("splitters/main", self.main_splitter.saveState())
        s.setValue("splitters/right", self.right_splitter.saveState())
        s.setValue("center/mode", self.center_view.mode)

        s.setValue("log/geometry", self.log_window.saveGeometry())
        s.setValue("log/visible", self.log_window.isVisible())

        # remember the data root so the next launch reopens it (see resolve_startup_root)
        update_user_config(last_root=self.folder_tree.root_path)

    def shutdown(self):
        """Stop the timers and the folder-monitor thread (safe to call more than once). Child
        widgets get no closeEvent, so this is what stops them when the window closes."""
        self.folder_tree._pause_monitoring()      # keeps the auto-jump setting as it is
        self._gc_timer.stop()
        self.center_view.live.live_plot.timer.stop()
        self.right_tabs.log_tab.timer.stop()

    def closeEvent(self, event):
        try:
            self.save_ui_settings()
        except Exception as e:
            logger.error(f"Failed to save UI settings: {e}", exc_info=True)
        finally:
            self.shutdown()
            super().closeEvent(event)


if __name__ == "__main__":
    # example code for starting the main data browser gui app window

    from acadia_gui.examples.instrument_client.ins_client import make_client_station
    # inst_station = make_client_station() # for setting instrument parameters from gui
    inst_station = None

    root_path = "/home/chao/Data"
    # root_path = "/home/rsl/Data"
    set_qt_scaling()
    app = QApplication(sys.argv)
    window = DataBrowser(root_path, inst_station)
    window.show()
    sys.exit(app.exec_())

