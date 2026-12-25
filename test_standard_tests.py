"""Proves the standard tests notice problems: a deliberately bad little web app must fail them."""
import importlib.util, json, sys, tempfile, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
s=importlib.util.spec_from_file_location("st",str(Path(__file__).resolve().parent / "standard_tests.py")); st=importlib.util.module_from_spec(s); s.loader.exec_module(st)
class Bad(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        p=self.path; code,kind,body=200,"text/html","<p>"+urllib.parse.unquote(p)+"</p><script src='/gone.js'></script>"+"x"*60
        if p=="/.env": body="SECRET_KEY=abc"
        elif p=="/gone.js": code=404
        elif p=="/openapi.json": kind,body="application/json",json.dumps({"paths":{"/api/people":{"get":{}},"/api/crash":{"get":{}}}})
        elif p=="/api/people": kind,body="application/json","[]"
        elif p=="/api/crash": code=500
        elif "no-such-page" in p: body="Traceback (most recent call last)"
        self.send_response(code); self.send_header("Content-Type",kind); self.send_header("Set-Cookie","sid=1")
        probe="https://release-ci.example"   # echo only the test's own origin, never a raw request value
        self.send_header("Access-Control-Allow-Origin",probe if self.headers.get("Origin")==probe else ""); self.send_header("Access-Control-Allow-Credentials","true")
        self.end_headers(); self.wfile.write(body.encode())
srv=ThreadingHTTPServer(("127.0.0.1",0),Bad); threading.Thread(target=srv.serve_forever,daemon=True).start()
q=lambda *_:None; url=f"http://127.0.0.1:{srv.server_port}/health"
got={n:x for n,x,_,_ in st.live_tests({"name":"x"},url,q)}
want={"live-home":"PASS","live-assets":"FAIL","live-errors":"FAIL","live-private":"FAIL","live-reflection":"FAIL","live-cors":"FAIL","live-headers":"WARN","live-cookies":"WARN","live-api":"FAIL","live-api-open":"WARN","live-api-list":"WARN"}
assert got==want,got
assert st.live_tests({"name":"x"},"http://127.0.0.1:9/",q)[0][1]=="FAIL"
t=Path(tempfile.mkdtemp()); (t/"a.py").write_text("<<<<<<< a\n=======\n>>>>>>> b\n"); (t/"e.js").write_text(""); (t/"test_x.py").write_text("def test_root(): pass")
r={n:x for n,x,_,_ in st.source_tests({"name":"x"},t,{f.name:f for f in t.iterdir()},q)}
assert r=={"source-conflicts":"FAIL","source-empty":"WARN","source-own-tests":"WARN"},r
m=lambda c,cmds=():{"name":"x","ci":{"tests":{"covers":c,"commands":list(cmds)}}}; ok=[("a",True,1)]
assert st.covered(m({"image-user":"test_x.py::test_root"}),t,ok)==({"image-user":"test_x.py::test_root"},[])
assert st.covered(m({"image-user":"test_x.py::test_root"}),t,[("a",False,1)])==({},[])      # own tests failed
assert st.covered(m({"image-user":"test_x.py::test_gone"}),t,ok)[0]=={}                     # renamed: not skipped, warned
assert len(st.covered(m({"image-user":"test_x.py::test_gone","typo":"test_x.py::test_root"}),t,ok)[1])==2
assert "image-packages" in st.covered(m({},["x php -l y"]),t,ok)[0]
assert st.live_tests({"name":"x"},url,q,{"live-api":"a::b"})[8][1]=="SKIP"                  # and live-api-open still works alone
acc={n:x for n,x,_,_ in st.live_tests({"name":"x","ci":{"standard_accepted":{"live-cors":"why"}}},url,q)}; assert acc["live-cors"]=="WARN"
print("standard tests self-test: ALL PASS")
