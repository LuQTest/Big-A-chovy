"""Only serve compiled local assets and registered Vue deep links."""
import mimetypes
from pathlib import Path

PAGES={'','radar','market','sectors','focus','watchlist','sources','settings','legacy','funds','screen'}
def serve(handler, root:Path, path:str):
    if path!='/v2' and not path.startswith('/v2/'):
        return False
    name=path[4:].rstrip('/')
    if name in PAGES:
        name='index.html'
    elif name=='api' or name.startswith('api/'):
        handler.reply({'error':'接口不存在'},404)
        return True
    elif not name.startswith(('assets/','vendor/')) or '..' in name or '%' in name:
        handler.send_error(404)
        return True
    base=(root/'frontend'/'dist').resolve()
    file=(base/name).resolve()
    if not file.is_relative_to(base) or not file.is_file():
        handler.send_error(404)
        return True
    content=file.read_bytes()
    handler.send_response(200)
    handler.send_header('Content-Type',(mimetypes.guess_type(name)[0] or 'text/plain')+'; charset=utf-8')
    handler.send_header('Content-Length',str(len(content)))
    handler.send_header('Cache-Control','no-store')
    handler.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
    handler.end_headers()
    handler.wfile.write(content)
    return True
