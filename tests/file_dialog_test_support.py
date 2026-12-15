"""Dialog stubs for entry-point tests; never opens a modal window."""
from __future__ import annotations

from unittest.mock import patch

from PySide6.QtWidgets import QDialog


class DialogStub:
    def __init__(self, *, result=QDialog.DialogCode.Accepted, new_name=None, destination=None, on_exec=None):
        self.result_code = result
        self.new_name = new_name
        self.destination = destination
        self.on_exec = on_exec

    def exec(self):
        if self.on_exec:
            self.on_exec()
        return self.result_code

    def deleteLater(self):
        return None


def patch_dialog(owner, name, **kwargs):
    return patch.object(owner, name, return_value=DialogStub(**kwargs))
