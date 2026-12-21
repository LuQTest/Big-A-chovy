"""Local personal research dashboard. One process, one collector at any time."""
import argparse
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
import webbrowser
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parent
SCRIPTS = ROOT.parent
sys.path.append(str(SCRIPTS))
PORT = 8765

def isolated_running():
    for port in (18769,8876):
        with socket.socket() as sock:
            if sock.connect_ex(('127.0.0.1',port))==0:
                return True
    return False

def legacy_cooling(root):
    path=root/'.em_cooldown'
    if not path.exists():
        return False
    parts=path.read_text().splitlines()
    n=int(parts[1]) if len(parts)>1 else 1
    return time.time()<float(parts[0])+(120,300,600)[min(2,max(n-1,0))]

def build_handler(parent,mode,busy):
    destination='legacy' if mode=='funds' else 'funds'
    class Handler(parent):
        def do_POST(self):
            if self.path!='/switch/'+destination:
                return super().do_POST()
            host=self.headers.get('Host')
            port=self.server.server_port
            if host not in (f'127.0.0.1:{port}',f'localhost:{port}') or self.headers.get('Origin')!='http://'+host:
                return self.send_error(403)
            if busy() or self.server.next_mode or isolated_running():
                return self.send_error(409,'Collection busy, cooling down or isolated dashboard running. Retry later.')
            self.server.next_mode=destination
            content='<meta charset="utf-8"><title>切换看板</title><p>正在切换，等待服务就绪…</p><script>setInterval(async()=>{try{const r=await fetch("/mode-ready",{cache:"no-store"});if(await r.text()==="TARGET")location.replace("/")}catch{}},700)</script>'.replace('TARGET',destination).encode()
            try:
                self.page(content)
            finally:
                self.server.shutdown()
        def page(self,data,mime='text/html; charset=utf-8'):
            self.send_response(200)
            self.send_header('Content-Type',mime)
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            if self.path=='/mode-ready':
                return self.page(mode.encode(),'text/plain')
            if mode=='legacy' and self.path.split('?')[0] in ('/','/index.html'):
                html=(SCRIPTS/'realtime_static/index.html').read_text()
                link='<form action="/switch/funds" method="post"><button class="btn" type="submit">返回新版</button></form>'
                return self.page(html.replace('</nav>',link+'</nav>',1).encode())
            return super().do_GET()
    return Handler

def main():
    import runtime_paths
    parser=argparse.ArgumentParser()
    parser.add_argument('--legacy',action='store_true')
    parser.add_argument('--no-browser',action='store_true')
    args=parser.parse_args()
    mode='legacy' if args.legacy else 'funds'
    if isolated_running():
        raise SystemExit('隔离看板仍在运行，请先停止隔离看板。')
    profile=runtime_paths.STATE_DIR/'.funds-v2'
    profile.mkdir(mode=0o700,parents=True,exist_ok=True)
    if mode=='legacy':
        config=profile/'sources.json'
        if config.exists() and json.loads(config.read_text()).get('until',0)>time.time():
            raise SystemExit('行情冷却中，请稍后切换。')
        sys.path.insert(0,str(SCRIPTS))
        os.environ.setdefault('A_SHARE_FUNDS_CAPTURE_DIR',str(SCRIPTS.parents[1]/'资金回放'))
        import realtime_dashboard as dash
        from web_workbench import WorkbenchHandler
        scheduler=dash.scheduler
        scheduler.fast_track.pilot=True
        scheduler.settings['fast_track_enabled']=True
        def busy():
            return scheduler.is_running or scheduler.is_prewarming or scheduler._screening_lock.locked() or legacy_cooling(runtime_paths.STATE_DIR)
        handler=build_handler(WorkbenchHandler,mode,busy)
    else:
        if legacy_cooling(runtime_paths.STATE_DIR):
            raise SystemExit('旧版行情冷却中，请稍后启动。')
        import eltdx
        import radar
        from fund_watchlist import codes
        codes()  # Validate existing state before attaching. Never import a test watchlist.
        os.environ['ELTDX_DATA_DIR']=str(profile/'tdx')
        (profile/'tdx').mkdir(exist_ok=True)
        ctl=radar.control=radar.Controller(profile,radar.guard,watch_path=runtime_paths.state_file('fund_watchlist.json'))
        handler=build_handler(radar.Handler,mode,lambda:ctl.manager.until>time.time())
    with ThreadingHTTPServer(('127.0.0.1',PORT),handler) as server:
        server.next_mode=None
        if mode=='legacy':
            dash._attach_server(server)
            scheduler.start()
        else:
            threading.Thread(target=radar.collect,daemon=True).start()
        print(f'{mode}: http://127.0.0.1:{PORT}/',flush=True)
        try:
            if not args.no_browser:
                webbrowser.open_new_tab(f'http://127.0.0.1:{PORT}/')
            server.serve_forever()
        except KeyboardInterrupt:
            return
        finally:
            if mode=='legacy':
                scheduler.stop()
                dash._detach_server(server)
            else:
                ctl.stop.set()
    if server.next_mode:
        os.execv(sys.executable,[sys.executable,str(ROOT/'desktop.py'),'--no-browser']+(['--legacy'] if server.next_mode=='legacy' else []))

if __name__=='__main__':
    main()
