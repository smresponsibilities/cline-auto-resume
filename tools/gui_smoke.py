# -*- coding: utf-8 -*-
"""Headless smoke test for the panel: builds the window, runs the loop 1s, closes."""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cline_auto_continue as m

app = m.App(m.load_config())
app.after(300, app.refresh_windows)
app.after(1000, app.on_close)
app.mainloop()
print("GUI_OK — panel built, polled, closed cleanly")
