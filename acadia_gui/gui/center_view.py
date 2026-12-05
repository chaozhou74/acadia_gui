"""
Centre panel of the data browser: a live plot view and a pulse-sequence view with
a ``Plot | SeeQuence`` toggle above them.

Exposes the same ``clear`` / ``load_images`` / ``set_theme`` interface as
:class:`~.plot_view.FigureDisplayWidget`, so it drops into ``main_data_browser``
in place of it -- the browser keeps calling the same three methods.

Only the view on screen does work. A folder selection loads it into the visible view
and marks the other one stale; that one loads when the user switches to it. Loading a
run into the live view processes its data (seconds for a large run), and tracing costs
~0.1-0.3 s, while folder clicks are frequent. The hidden live view also stops polling.
"""
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFontMetrics
from PyQt5.QtWidgets import (QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                             QStackedWidget, QVBoxLayout, QWidget)

from .plot_view import FigureDisplayWidget

# Compatibility layer: the SeeQuence view needs the acadia_qmsmt.sequence_viz of qmsmt
# QMSMT_REQUIRED or later. The installed qmsmt reports its version in acadia_qmsmt.__version__
# (acadia_qmsmt/_version.py, bumped on every commit; versions before 1.1.0 have none). With an
# older or unversioned qmsmt the sequence panel is not imported at all, and CenterView greys the
# toggle out with a hover saying which version is needed and which is installed.
QMSMT_REQUIRED = (1, 1, 0)


def _sequence_unavailable():
    """Why the SeeQuence view cannot be used with the installed qmsmt, or None."""
    needed = ".".join(map(str, QMSMT_REQUIRED))
    try:
        import acadia_qmsmt
    except ImportError:
        return f"SeeQuence needs acadia_qmsmt {needed} or later; acadia_qmsmt is not installed"
    try:
        installed = tuple(int(part) for part in acadia_qmsmt.__version__.split("."))
    except (AttributeError, ValueError):
        installed = None
    if installed is None or installed < QMSMT_REQUIRED:
        have = ".".join(map(str, installed)) if installed else "a version older than 1.1.0"
        return (f"SeeQuence needs acadia_qmsmt {needed} or later; installed: {have} "
                f"({list(acadia_qmsmt.__path__)[0]})")
    return None


SEQUENCE_UNAVAILABLE_TIP = _sequence_unavailable()
SequenceWidget = None
if SEQUENCE_UNAVAILABLE_TIP is None:
    try:
        from .sequence_view import SequenceWidget
    except ImportError as exc:
        SEQUENCE_UNAVAILABLE_TIP = f"SeeQuence cannot load: {exc}"
SEQUENCE_AVAILABLE = SequenceWidget is not None

LIVE, SEQUENCE = 0, 1


class CenterView(QWidget):
    """Live plot view + pulse-sequence view, switched by a header toggle."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.live = FigureDisplayWidget()
        # None when sequence_viz is unavailable -- the toggle is disabled, so the view is
        # never shown, but guard every use of it below anyway.
        self.sequence = SequenceWidget() if SEQUENCE_AVAILABLE else None

        self._folder = None
        self._is_data_folder = True
        self._sequence_dirty = True      # sequence needs a (re)trace before showing
        self._live_dirty = False         # live view shows another folder than self._folder
        self._live_paused = False        # its poll timer was stopped when it was hidden

        self.stack = QStackedWidget()
        self.stack.insertWidget(LIVE, self.live)
        if self.sequence is not None:
            self.stack.insertWidget(SEQUENCE, self.sequence)

        # compact segmented toggle -- two adjacent checkable buttons, exclusivity
        # enforced in set_mode
        self.btn_live = QPushButton("Plot")
        self.btn_sequence = QPushButton("SeeQuence")
        for button in (self.btn_live, self.btn_sequence):
            button.setCheckable(True)
            button.setObjectName("viewToggle")     # styled clickable in the themes
        self.btn_live.setChecked(True)
        self.btn_live.clicked.connect(lambda: self.set_mode(LIVE))
        self.btn_sequence.clicked.connect(lambda: self.set_mode(SEQUENCE))

        # what actually gets added to the header for the SeeQuence toggle: the bare button
        # when available, else a greyed (disabled) button. Qt won't show a tooltip on a
        # disabled widget, so the hover reason goes on an enabled wrapper around it.
        self._sequence_toggle = self.btn_sequence
        if not SEQUENCE_AVAILABLE:
            self.btn_sequence.setEnabled(False)
            self.btn_sequence.setToolTip(SEQUENCE_UNAVAILABLE_TIP)
            wrapper = QWidget()
            wrapper.setToolTip(SEQUENCE_UNAVAILABLE_TIP)
            inner = QHBoxLayout(wrapper)
            inner.setContentsMargins(0, 0, 0, 0)
            inner.addWidget(self.btn_sequence)
            self._sequence_toggle = wrapper

        # the selected folder's path, shown in the header and elided when too long
        self.path_label = QLabel("")
        self.path_label.setObjectName("centerPath")
        self.path_label.setToolTip("")
        # a deep path must not dictate the widget's width -- elide instead
        self.path_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._full_path = ""

        header = QHBoxLayout()
        header.setSpacing(6)                        # two distinct, clickable buttons
        header.addWidget(self.btn_live)
        header.addWidget(self._sequence_toggle)
        header.addSpacing(12)
        header.addWidget(self.path_label, 1)        # fills the row; elides when long

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(header)
        layout.addWidget(self.stack, stretch=1)

    # ---------------- mode ----------------

    @property
    def mode(self):
        return self.stack.currentIndex()

    def set_mode(self, index):
        """Show LIVE or SEQUENCE; trace the sequence lazily the first time it shows."""
        if index == SEQUENCE and self.sequence is None:
            return                        # sequence_viz unavailable; toggle is disabled
        self.btn_live.setChecked(index == LIVE)
        self.btn_sequence.setChecked(index == SEQUENCE)
        self.stack.setCurrentIndex(index)
        timer = self.live.live_plot.timer
        if index == SEQUENCE:
            if timer.isActive():            # no polling a run nobody is looking at
                timer.stop()
                self._live_paused = True
            if self._sequence_dirty:
                self.sequence.load_folder(self._folder)   # never raises
                self._sequence_dirty = False
        elif self._live_dirty:
            self._live_paused = False
            self._live_dirty = False
            if self._folder:
                self.live.load_images(self._folder, is_data_folder=self._is_data_folder)
        elif self._live_paused:
            self._live_paused = False
            timer.start()                   # same folder: carry on where it left off

    # ---------------- FigureDisplayWidget-compatible interface ----------------

    def load_images(self, folder_path, is_data_folder=True):
        """Refresh the live view now; mark the sequence view for lazy re-trace."""
        self._folder = folder_path
        self._is_data_folder = is_data_folder
        self._full_path = str(folder_path) if folder_path else ""
        self._update_path_label()
        if self.mode == SEQUENCE and self.sequence is not None:
            self.sequence.load_folder(folder_path)
            self._sequence_dirty = False
            self.live.live_plot.stop()      # it would keep polling the previous run
            self._live_dirty, self._live_paused = True, False
        else:
            self.live.load_images(folder_path, is_data_folder=is_data_folder)
            self._sequence_dirty = True

    def will_process(self, folder_path, is_data_folder=True):
        """Whether ``load_images`` would process the run's data now (the live view is showing)."""
        return self.mode != SEQUENCE and self.live.will_process(folder_path, is_data_folder)

    def clear(self):
        self.live.clear()
        if self.sequence is not None:
            self.sequence.clear()
        self._folder = None
        self._sequence_dirty = True
        self._live_dirty = self._live_paused = False
        self._full_path = ""
        self._update_path_label()

    def set_theme(self, theme_name):
        self.live.set_theme(theme_name)
        if hasattr(self.sequence, "set_theme"):
            self.sequence.set_theme(theme_name)

    # ---------------- header path label ----------------

    def _update_path_label(self):
        metrics = QFontMetrics(self.path_label.font())
        self.path_label.setText(metrics.elidedText(
            self._full_path, Qt.ElideMiddle, max(self.path_label.width(), 0)))
        self.path_label.setToolTip(self._full_path)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_path_label()
