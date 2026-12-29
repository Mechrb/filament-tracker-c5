"""A stand-in for OrcaSlicer: enough of its `orca` module to load and drive the built plugin."""
import importlib.util, json, pathlib, shutil, sys, types

BUILT = pathlib.Path(__file__).parent.parent / "filament_tracker_c5_any.py"


def load(datadir, tag="a"):
    host = types.SimpleNamespace(registered=[], permissions={}, posted=[], notes=[])
    orca = types.ModuleType("orca")
    orca.base = type("base", (), {})
    orca.plugin = lambda cls: setattr(host, "package", cls) or cls
    orca.register_capability = host.registered.append
    orca.request_permissions = lambda **kw: host.permissions.update(kw)

    class Pages:
        def post_message(self, data):
            host.posted.append(json.loads(json.dumps(data, allow_nan=False)))
    orca.pages = types.SimpleNamespace(PagesPluginCapabilityBase=Pages)
    orca.host = types.SimpleNamespace(ui=types.SimpleNamespace(
        NotificationLevel=types.SimpleNamespace(RegularNotificationLevel=1),
        push_notification=lambda level, text, *a: host.notes.append(text)))
    sys.modules["orca"] = orca
    folder = pathlib.Path(datadir) / "orca_plugins" / "filament_tracker_c5_any.py"
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copy(BUILT, folder / BUILT.name)
    spec = importlib.util.spec_from_file_location("ftc5_" + tag, folder / BUILT.name)
    host.module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host.module)
    host.package().register_capabilities()
    return host


def send(host, page, do, /, **body):
    host.posted.clear()
    page.on_message({"id": 1, "do": do, "body": body})
    return host.posted[-1]
