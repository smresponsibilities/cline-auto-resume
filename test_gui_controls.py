"""Windows Tk smoke test: exercise every option, not only construct panel."""
import os
import tempfile
from unittest.mock import patch
from cline_auto_continue import App, DEFAULT_CONFIG, long_run_options, load_config

with tempfile.TemporaryDirectory() as tmp:
    with patch("cline_auto_continue.CONFIG_PATH", os.path.join(tmp, "config.json")), \
         patch("cline_auto_continue.LOG_PATH", os.path.join(tmp, "test.log")), \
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
            app.goal_var.set("synthetic goal")
            app.message_box.delete("1.0", "end")
            app.message_box.insert("1.0", "synthetic continuation")
            app._save_options()
            with patch("cline_auto_continue.ResourceMonitor.start"):
                app._apply_run_options(long_run_options(True))
            saved = load_config()
            assert saved["max_run_minutes"] == 900 and saved["goal_max_sends"] == 500
            assert saved["idle_quiet_s"] == 30 and saved["freeinference_daily_reset"]
            assert app.option_vars["dry_run"].get() and not app.option_vars["auto_approve"].get()
            assert app.option_vars["auto_continue"].get() and not app.option_vars["auto_handover"].get()
            assert app.goal_var.get() == "synthetic goal" and "synthetic continuation" in app.message_box.get("1.0","end")
            assert "900 min" in app.run_settings_var.get()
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
