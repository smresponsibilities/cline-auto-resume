"""Windows Tk smoke test: exercise every option, not only construct panel."""
import os
import tempfile
from unittest.mock import patch
from cline_auto_continue import App, DEFAULT_CONFIG

with tempfile.TemporaryDirectory() as tmp:
    with patch("cline_auto_continue.CONFIG_PATH", os.path.join(tmp, "config.json")), \
         patch("cline_auto_continue.MonitorWorker.start"), \
         patch("cline_auto_continue.MonitorWorker.join"):
        app = App({**DEFAULT_CONFIG, "monitor_chrome": False})
        try:
            app.update_idletasks()
            for key, button in app.option_buttons.items():
                before = app.option_vars[key].get()
                button.invoke()
                assert app.option_vars[key].get() != before, key
                assert button.cget("text").startswith("OFF" if before else "ON"), key
                button.invoke()
                assert app.option_vars[key].get() == before, key
            app.windows = [(123, "Cline Desktop")]
            app.window_box["values"] = ["Cline Desktop [hwnd 123]"]
            app.window_box.current(0)
            app._start_selected()
            commands = []
            while not app.worker.cmds.empty():
                commands.append(app.worker.cmds.get_nowait())
            assert commands[-2:] == [("select_window",123),("start",None)], commands
            print("GUI option toggles and explicit window selection passed")
        finally:
            app.on_close()
