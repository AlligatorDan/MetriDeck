"""The instrument list's "+ Add instrument…" row: add a meter, scan for one, remove one.

Nothing clicked here is done on the GUI thread. The instrument list can wait a minute for its lock (a scan
holds it), a scan tries every port on the computer, and telling the running service is a socket round trip -
so the scan and each change run on a thread that is not the GUI thread and come back as a signal. The page
rereads the instrument list when a change lands, which is also what stops a removed meter's thread and drains
its saves.

They run on the process's global thread pool rather than one the dialog owns, because `QThreadPool` waits for
its tasks when it is destroyed: a pool inside the dialog would freeze the GUI for that minute-long lock wait
the moment the person closed the dialog, or the window, while a job was still waiting. The dialog keeps one
job at a time itself, and a job that outlives its dialog is held (with the signals object it reports through)
until it has reported, so what it found lands on the dialog if the dialog is still there and is dropped if it
is not.

A change is always saved first and the service is told afterwards, through a connection that owns nothing:
`find_service` never starts a service, and the hello is a sharing protocol-2 client that names no instrument
(the Hantek is the default there and naming it would queue us behind whoever is using it).
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot
from PySide6.QtWidgets import (QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QPushButton, QVBoxLayout, QWidget)

from ..auxio.files import left_out, take_in
from ..auxio.profile import IoProfile
from ..drivers.loader import REGISTRY
from ..errors import DsoError
from ..instruments import registry
from ..instruments.models import all_models, get_model
from ..instruments.registry import HANTEK, Found, InstrumentConfig, load_instruments
from ..service import launch
from ..service.client import RemoteTransport

log = logging.getLogger(__name__)

# What each outcome needs the person to know, after the change itself was saved.
SAVED = "The running MetriDeck service is using the new instrument list."
NOT_RUNNING = ("No MetriDeck service is running, so it was not told; it will use the new instrument list "
               "when one starts.")
OLDER_SERVICE = ("The running MetriDeck service is older than this MetriDeck; restart it to use the new "
                 "instrument list.")
LOCKED = f"The running service could not read the instrument list again: {registry.RELOAD_LOCKED}"
NOT_TOLD = "The running service could not be told: {error}"

SCAN_TIP = ("Ask every COM port that is neither configured nor one the MetriDeck service has to identify "
            "itself. Nothing is changed, and the ports the service has are never opened.")
DEMO_SCAN_TIP = "The demo has its own simulated meters, so there is nothing here to scan for."

# A job outlives the dialog that started it when the person closes the dialog, or the window, while it is
# waiting for the instrument list's lock. Both kinds of task report through a `QObject` of their own and are
# owned by Python (`setAutoDelete(False)`), so each one is kept here until it has reported: nothing may
# collect a task, or the object it reports through, under the thread that is running it. Its dialog is kept
# with it, so the result reaches that dialog when it is still there; when its C++ side has gone, Qt drops the
# queued call and the change the job already saved stands.
_IN_FLIGHT: set[QRunnable] = set()


def start_task(task: QRunnable) -> None:
    """On the global thread pool; whoever started it may be gone when it reports (`_IN_FLIGHT`)."""
    _IN_FLIGHT.add(task)
    task.reports.done.connect(lambda *_: _IN_FLIGHT.discard(task))
    QThreadPool.globalInstance().start(task)


def read_files_again() -> str:
    """The description files may have been corrected: this program reads them again, and then the running service. What to
    say to the person."""
    before = len(registry.entries_of_unknown_models())
    REGISTRY.reload()
    still = len(left_out())
    return "" if still and still == before else tell_service()


def tell_service() -> str:
    """Have a running service read the instrument list again, and say what the person has to do next.

    Never starts a service and never works on an instrument: an older service would take a protocol-1 hello
    for the scope's and queue it behind its lock, so one that does not speak protocol 2 is not asked at all.
    """
    try:
        endpoint = launch.find_service()
        if endpoint is None:
            return NOT_RUNNING
        status = launch.fetch_status(endpoint, protocol=2)
        if status is None:                      # it stopped between looking and asking
            return NOT_RUNNING
        if status.get("protocol", 1) < 2:
            return OLDER_SERVICE
        connection = RemoteTransport.connect(endpoint, kind="client", share=True, protocol=2, name="MetriDeck")
        try:
            connection.reload_instruments()     # the one request that needs no instrument
        finally:
            connection.close()                  # says bye: nothing of ours is left connected
    except (DsoError, OSError) as e:
        if str(e) == registry.RELOAD_LOCKED:    # a scan has the list: its own message, not "restart it"
            return LOCKED
        log.warning("could not tell the MetriDeck service about the instrument list: %s", e)
        return NOT_TOLD.format(error=e)
    return SAVED


class AddInstrumentDialog(QDialog):
    """Model and port to add, a scan to fill them in, and the configured list with Remove (never on the Hantek)."""

    message = Signal(str)                   # a refusal or a scan that could not run: nothing changed
    change_finished = Signal(str)           # the list changed; the sentence about the running service
    job_finished = Signal()                 # a job landed: a dialog that is closed may be deleted now

    def __init__(self, *, scan: Callable[..., list[Found]] = registry.scan,
                 list_ports: Callable[[], list[str]] | None = None,
                 demo: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add instrument")
        self._scan = scan
        # `registry` keeps its port lister private; the dialog only uses it to fill the port box, and a stub
        # one here (or a machine without pyserial) never stops a change being made.
        self._list_ports = list_ports if list_ports is not None else registry._computer_ports
        self._demo = False
        self._configured: list[InstrumentConfig] = []       # the instrument list as it was read last
        self._busy = False                      # one job at a time: a scan holds the list's lock
        self._change: ChangeTask | None = None
        self._scan_task: _ScanTask | None = None
        self._file_task: _FileTask | None = None
        self._file = Path()                     # the description file that was chosen last
        # and deliberately no pool of its own: `QThreadPool` waits for its tasks when it is destroyed, and
        # that wait (a job can hold the list's lock for a minute) would be the GUI freezing. See the top.

        self.model_combo = QComboBox()
        self._fill_models(None)
        self.file_button = QPushButton("From a file…")
        self.file_button.setToolTip("An I/O board by its description file, which is checked and copied into the profile folder")
        self.file_button.clicked.connect(self._on_file)
        self.question = self._build_question()
        self.name_edit = QLineEdit()
        self.name_edit.setToolTip("What scripts and commands call it: up to 32 of a-z, 0-9 and -. Empty: the name shown here.")
        self._port_label = QLabel("Port")
        self.port_combo = QComboBox()
        self.port_combo.setEditable(True)
        self.port_combo.setToolTip("A COM port that no other instrument is using")
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)

        self.scan_button = QPushButton("Scan")
        self.scan_button.clicked.connect(self._on_scan)
        self.scan_status = QLabel("")
        self.scan_status.setWordWrap(True)
        self.results = QListWidget()
        self.results.itemDoubleClicked.connect(self._fill_form)
        self.add_button = QPushButton("Add")
        self.add_button.clicked.connect(self._on_add)

        self.configured_list = QListWidget()
        self.configured_list.currentItemChanged.connect(lambda *_: self._paint_buttons())
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(self._on_remove)

        self.result_label = QLabel("")
        self.result_label.setWordWrap(True)
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.close)

        form = QGridLayout()
        form.addWidget(QLabel("Model"), 0, 0)
        form.addWidget(self.model_combo, 0, 1)
        form.addWidget(self.file_button, 0, 2)
        form.addWidget(self._port_label, 1, 0)
        form.addWidget(self.port_combo, 1, 1, 1, 2)
        form.addWidget(QLabel("Name"), 2, 0)
        form.addWidget(self.name_edit, 2, 1, 1, 2)
        form.setColumnStretch(1, 1)
        buttons = QHBoxLayout()
        buttons.addWidget(self.add_button)
        buttons.addStretch(1)
        buttons.addWidget(self.remove_button)
        scan_row = QHBoxLayout()
        scan_row.addWidget(self.scan_button)
        scan_row.addWidget(self.scan_status, 1)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.question)
        layout.addLayout(scan_row)
        layout.addWidget(self.results)
        layout.addWidget(QLabel("Configured instruments"))
        layout.addWidget(self.configured_list)
        layout.addLayout(buttons)
        layout.addWidget(self.result_label)
        layout.addWidget(self.close_button)
        self.setMinimumWidth(460)

        self.set_demo(demo)
        self._on_model_changed()
        self.refresh()

    # ---- what may be asked ----------------------------------------------------------------------------
    def set_demo(self, demo: bool) -> None:
        """Demo mode answers its own simulated meters: there is nothing on this computer to scan for."""
        self._demo = bool(demo)
        self.scan_button.setToolTip(DEMO_SCAN_TIP if self._demo else SCAN_TIP)
        self._paint_buttons()

    def refresh(self) -> None:
        """Reread the ports and the instrument list: another MetriDeck program may have changed either."""
        configured = load_instruments()
        self._configured = configured
        self._fill_ports(configured)
        self._fill_configured(configured)
        self._suggest_a_name()
        self._paint_buttons()

    def configured_ids(self) -> list[str]:
        return [self.configured_list.item(row).data(Qt.UserRole) for row in range(self.configured_list.count())]

    def select_configured(self, ident: str) -> None:
        for row, row_ident in enumerate(self.configured_ids()):
            if row_ident == ident:
                self.configured_list.setCurrentRow(row)
                return

    def busy(self) -> bool:
        """A job is running: no second one may start, and this dialog may not be deleted while it runs."""
        return self._busy

    def _paint_buttons(self) -> None:
        ident = self._current_configured()
        self.add_button.setEnabled(not self._busy)
        self.file_button.setEnabled(not self._busy)
        self.question.setEnabled(not self._busy)
        self.scan_button.setEnabled(not self._busy and not self._demo)
        self.remove_button.setEnabled(not self._busy and ident is not None and ident != HANTEK.id)
        if ident is None:
            self.remove_button.setToolTip("Choose the instrument to remove")
        elif ident == HANTEK.id:
            self.remove_button.setToolTip("The Hantek is built in: it cannot be removed")
        else:
            self.remove_button.setToolTip("Remove this instrument from MetriDeck")

    def _current_configured(self) -> str | None:
        item = self.configured_list.currentItem()
        return None if item is None else item.data(Qt.UserRole)

    # ---- filling the form ------------------------------------------------------------------------------
    def _fill_models(self, chosen: str | None) -> None:
        self.model_combo.clear()
        for model in all_models().values():
            if model.addable:
                self.model_combo.addItem(model.display_name, model.id)
        if chosen is not None:
            self.model_combo.setCurrentIndex(self.model_combo.findData(chosen))

    def _suggest_a_name(self) -> None:
        model = self.model_combo.currentData()
        self.name_edit.setPlaceholderText(registry.free_id(model, self._configured) if isinstance(model, str) else "")

    @Slot()
    def _on_model_changed(self) -> None:
        model_id = self.model_combo.currentData()
        desc = get_model(model_id) if isinstance(model_id, str) else None
        conn = desc.connection if desc is not None else "serial"
        le = self.port_combo.lineEdit()
        if conn == "tcp":
            self._port_label.setText("Address")
            self.port_combo.setToolTip("TCP/IP address (e.g. tcp://192.168.1.50:5025 or 192.168.1.50:5025)")
            if le is not None:
                le.setPlaceholderText("tcp://192.168.1.50:5025")
        elif conn == "visa":
            self._port_label.setText("Resource")
            self.port_combo.setToolTip("VISA resource string (e.g. TCPIP0::192.168.1.50::INSTR)")
            if le is not None:
                le.setPlaceholderText("TCPIP0::192.168.1.50::INSTR")
        else:
            self._port_label.setText("Port")
            self.port_combo.setToolTip("A COM port that no other instrument is using")
            if le is not None:
                le.setPlaceholderText("COM6")
        self._suggest_a_name()

    def _fill_ports(self, configured: list[InstrumentConfig]) -> None:
        taken = {registry.normalize_port(c.port) for c in configured if c.port}
        ports = registry.free_ports(self._seen_ports(), configured)
        current = registry.normalize_port(self.port_combo.currentText())
        self.port_combo.blockSignals(True)
        self.port_combo.clear()
        self.port_combo.addItems(ports)
        self.port_combo.setCurrentText("" if current in taken else current)
        self.port_combo.blockSignals(False)

    def _seen_ports(self) -> list[str]:
        try:
            return list(self._list_ports())
        except Exception as e:  # noqa: BLE001 - no pyserial, or Windows is being difficult about its ports
            log.info("the COM ports could not be listed: %s", e)
            self.scan_status.setText("The COM ports could not be listed; type the port instead.")
            return []

    def _fill_configured(self, configured: list[InstrumentConfig]) -> None:
        was = self._current_configured()
        self.configured_list.blockSignals(True)
        self.configured_list.clear()
        for config in configured:
            desc = get_model(config.model)
            name = desc.display_name if desc is not None else config.model
            ep = config.endpoint
            called = "" if config.id == config.model else f" · {config.id}"
            item = QListWidgetItem(f"{name} (built in)" if config.id == HANTEK.id else f"{name} · {ep}{called}")
            item.setData(Qt.UserRole, config.id)
            self.configured_list.addItem(item)
        self.configured_list.blockSignals(False)
        self.select_configured(was if was in self.configured_ids() else HANTEK.id)

    @Slot(object)
    def _fill_form(self, item: QListWidgetItem) -> None:
        """Double-clicking a scan result fills the form with it: the port and model the meter named."""
        found = item.data(Qt.UserRole)
        if found is None:
            return
        row = self.model_combo.findData(found.model)
        if row >= 0:
            self.model_combo.setCurrentIndex(row)
        self.port_combo.setCurrentText(found.port)
        desc = get_model(found.model)
        name = desc.display_name if desc is not None else found.model
        self.result_label.setText(f"{name} on {found.port}: press Add to use it, or Scan again")

    # ---- a board from its description file ----------------------------------------------------------------
    def _build_question(self) -> QWidget:
        """Below the form, only while there is something to be asked: may the file that is there be replaced?"""
        question = QWidget()
        self._question_label = QLabel()
        self._question_label.setWordWrap(True)
        replace, keep = QPushButton("Replace it"), QPushButton("Keep the old one")
        replace.clicked.connect(lambda: self._take_in(replace=True))
        keep.clicked.connect(question.hide)
        row = QHBoxLayout()
        for button in (replace, keep):
            button.setAutoDefault(False)
            row.addWidget(button)
        row.addStretch(1)
        layout = QVBoxLayout(question)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._question_label)
        layout.addLayout(row)
        question.hide()
        return question

    @Slot()
    def _on_file(self) -> None:
        picker = QFileDialog(self)
        picker.setOption(QFileDialog.DontUseNativeDialog)
        picker.setAttribute(Qt.WA_DeleteOnClose)
        picker.setWindowTitle("The description file of an I/O board")
        picker.setNameFilter("Description files (*.yaml *.yml);;All files (*)")
        picker.setFileMode(QFileDialog.ExistingFile)
        picker.fileSelected.connect(self._file_selected)
        picker.show()

    @Slot(str)
    def _file_selected(self, name: str) -> None:
        if name and not self._busy:
            self._file = Path(name)
            self._take_in(replace=False)

    def _take_in(self, *, replace: bool) -> None:
        self.question.hide()
        file = self._file
        task = _FileTask(lambda: take_in(file, replace=replace))
        task.reports.done.connect(self._on_file_done)
        self._file_task = task
        self._start(task)

    @Slot(object, object)
    def _on_file_done(self, profile: object, error: object) -> None:
        self._file_task = None
        self._finish()
        if isinstance(error, FileExistsError):
            self.result_label.setText("")
            self._question_label.setText(f"{error.filename} is there already, and says something else. Replace it with "
                                         f"{self._file}?")
            self.question.show()
        elif error is not None:
            self._refuse(f"Not used: {error}")
        else:
            self._fill_models(profile.id)
            self.result_label.setText(f"{profile.display_name} is in the list of models now: choose where it is connected, and "
                                      "press Add")

    # ---- the jobs, off the GUI thread -------------------------------------------------------------------
    @Slot()
    def _on_scan(self) -> None:
        if self._busy or self._demo:
            return
        task = _ScanTask(self._scan)
        task.reports.done.connect(self._on_scan_done)
        self._scan_task = task
        self._start(task)

    @Slot(object, str)
    def _on_scan_done(self, found: object, error: str) -> None:
        self._scan_task = None
        self._finish()
        self.results.clear()
        if error:
            self.scan_status.setText("The scan stopped; nothing was changed.")
            self.message.emit(f"The scan stopped: {error}")
        elif not found:
            self.scan_status.setText("Nothing else answered. Nothing was changed.")
        else:
            for item in found:
                desc = get_model(item.model)
                name = desc.display_name if desc is not None else item.model
                row = QListWidgetItem(f"{name} on {item.port} — {item.identity}")
                row.setData(Qt.UserRole, item)
                self.results.addItem(row)
            self.scan_status.setText(f"Found {len(found)}. Double-click one to fill the form, then Add.")
        self.refresh()

    @Slot()
    def _on_add(self) -> None:
        if self._busy:
            return
        model, target = self.model_combo.currentData(), self.port_combo.currentText().strip()
        desc = get_model(model) if isinstance(model, str) else None
        if not target:
            if desc is not None and desc.connection in ("tcp", "visa"):
                self._refuse("Not added: type the network or VISA address for the instrument.")
            else:
                self._refuse("Not added: choose or type the COM port the meter is on.")
            return
        name = self.name_edit.text().strip() or None
        task = ChangeTask(lambda: AddInstrumentDialog._added(model, target, name))   # pins no dialog in _IN_FLIGHT
        task.reports.done.connect(self._on_change_done)
        self._change = task
        self._start(task)

    @staticmethod
    def _added(model: str, target: str, ident: str | None) -> str:
        desc = get_model(model)
        if desc is not None and desc.connection in ("tcp", "visa"):
            config = registry.add_instrument(model, address=target, id=ident)
        else:
            config = registry.add_instrument(model, target, id=ident)   # waits for the list's lock, which a scan holds
        name = desc.display_name if desc is not None else config.model
        return f"Added {name} on {config.endpoint}. {tell_service()}"

    @Slot()
    def _on_remove(self) -> None:
        ident = self._current_configured()
        if self._busy or ident is None or ident == HANTEK.id:
            return
        whole = self.parent().window() if self.parent() is not None else None
        ask = getattr(whole, "before_removal", None)        # (the main window: it knows what is on)
        if ask is None:
            self._remove(ident)
        else:
            ask(ident, lambda: self._remove(ident))

    def _remove(self, ident: str) -> None:
        if self._busy:
            return
        task = ChangeTask(lambda: AddInstrumentDialog._removed(ident))
        task.reports.done.connect(self._on_change_done)
        self._change = task
        self._start(task)

    @staticmethod
    def _removed(ident: str) -> str:
        config = next((c for c in load_instruments() if c.id == ident), None)
        registry.remove_instrument(ident)
        desc = get_model(config.model) if config is not None else None
        name = desc.display_name if desc is not None else ident
        return f"Removed {name}. {tell_service()}"

    def _start(self, task: QRunnable) -> None:
        self._busy = True
        self._paint_buttons()
        start_task(task)

    def _finish(self) -> None:
        self._busy = False
        self._paint_buttons()
        self.job_finished.emit()                    # a dialog the person closed while this ran can go now

    @Slot(str, str)
    def _on_change_done(self, note: str, error: str) -> None:
        self._change = None
        self._finish()
        if error:
            self._refuse(f"Not changed: {error}")
            self.refresh()                          # whatever the list says now, including this change
            return
        self.refresh()
        if self.name_edit.text().strip() in self.configured_ids():
            self.name_edit.clear()
        self.result_label.setText(note)
        self.change_finished.emit(note)

    def _refuse(self, text: str) -> None:
        self.result_label.setText(text)
        self.message.emit(text)


class ChangeTask(QRunnable):
    """One change to the instrument list: the list itself, then the running service. Both may wait; neither
    waits on the GUI thread, and the change is saved even when the service cannot be told."""

    class Reports(QObject):
        done = Signal(str, str)         # what to tell the person, and what went wrong (one of them empty)

    def __init__(self, change: Callable[[], str]) -> None:
        super().__init__()
        self.change = change
        self.reports = self.Reports()
        self.setAutoDelete(False)               # Python keeps it (the dialog, and `_IN_FLIGHT`) until it reports

    def run(self) -> None:
        try:
            note, error = self.change(), ""
        except Exception as e:  # noqa: BLE001 - the dialog says what went wrong and lets the person try again
            log.warning("the instrument list was not changed: %s", e)
            note, error = "", str(e)
        self.reports.done.emit(note, error)


class _FileTask(QRunnable):
    """A description file is checked and copied: the disk may take its time."""

    class Reports(QObject):
        done = Signal(object, object)   # what it describes, or the exception

    def __init__(self, take: Callable[[], IoProfile]) -> None:
        super().__init__()
        self.take = take
        self.reports = self.Reports()
        self.setAutoDelete(False)               # Python keeps it (the dialog, and `_IN_FLIGHT`) until it reports

    def run(self) -> None:
        profile, error = None, None
        try:
            profile = self.take()
        except Exception as e:  # noqa: BLE001 - the dialog says what is wrong with the file
            error = e
        self.reports.done.emit(profile, error)


class _ScanTask(QRunnable):
    """The scan: every port that is neither configured nor one the service has, asked to identify itself."""

    class Reports(QObject):
        done = Signal(object, str)      # the meters found (None: the scan could not run), and the error

    def __init__(self, scan: Callable[[], list[Found]]) -> None:
        super().__init__()
        self.scan = scan
        self.reports = self.Reports()
        self.setAutoDelete(False)               # Python keeps it (the dialog, and `_IN_FLIGHT`) until it reports

    def run(self) -> None:
        try:
            found, error = self.scan(), ""
        except Exception as e:  # noqa: BLE001 - a scan that cannot run says why, and changes nothing
            log.warning("the scan stopped: %s", e)
            found, error = None, str(e)
        self.reports.done.emit(found, error)
