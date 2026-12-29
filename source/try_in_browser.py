"""Shows the built plugin's tab in a normal browser, for development. Usage: python try_in_browser.py DATA_FOLDER"""
import json, pathlib, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, str(pathlib.Path(__file__).parent))
from fake_orca import load
host = load(sys.argv[1]); page = host.registered[0](); lock = threading.Lock()
SHIM = """<script>window.orca={h:[],onMessage(f){this.h.push(f)},postMessage(m){fetch('/m',{method:'POST',body:JSON.stringify(m)}).then(r=>r.json()).then(a=>a.forEach(x=>this.h.forEach(f=>f(x))))}}</script>"""
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, body, kind):
        self.send_response(200); self.send_header("Content-Type", kind + "; charset=utf-8"); self.end_headers(); self.wfile.write(body.encode())
    def do_GET(self): self.out(page.get_ui().replace("<head>", "<head>" + SHIM, 1), "text/html")
    def do_POST(self):
        m = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with lock:
            host.posted.clear()
            if m["do"] == "connect" and m["body"].get("serial") == "from-this-computer":
                m["body"] = json.loads((pathlib.Path.home() / ".config/creator5/config.json").read_text("utf-8"))
            page.on_message(m); self.out(json.dumps(host.posted), "application/json")
HTTPServer(("127.0.0.1", 8798), H).serve_forever()
