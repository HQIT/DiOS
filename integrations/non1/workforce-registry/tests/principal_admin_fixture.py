"""Real loopback SDK transport into the DiOS ASGI fixture, no CLI fallback."""
import asyncio
import copy
import hashlib
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer

async def start(owner):
    loop=asyncio.get_running_loop();token=secrets.token_urlsafe(32)
    manager=copy.deepcopy(owner.directory['principals']['a'])
    manager.update(subject='principal-manager',actor='platform-manager',profiles={},objects={},principal_management={k:['principal.read','principal.set_enabled'] for k in owner.directory['principals']})
    manager['tokens'][0]['sha256']=hashlib.sha256(token.encode()).hexdigest()
    owner.directory['principals']['manager']=manager;owner.save()
    credential=owner.root/'principal-manager.token';credential.write_text(token);credential.chmod(0o600)
    owner.admin_http_calls=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def handle_request(self):
            raw=self.rfile.read(int(self.headers.get('Content-Length','0')))
            owner.admin_http_calls.append((self.command,self.path,raw))
            async def request():
                return await owner.client.request(self.command,self.path,content=raw,headers=dict(self.headers))
            response=asyncio.run_coroutine_threadsafe(request(),loop).result(timeout=20)
            if self.command=='PUT' and getattr(owner,'drop_admin_responses',0)>0:
                owner.drop_admin_responses-=1
                self.connection.shutdown(socket.SHUT_RDWR);self.connection.close();return
            self.send_response(response.status_code)
            for key in ('Content-Type','X-DiOS-Runtime-Contract'):
                if key in response.headers:self.send_header(key,response.headers[key])
            self.send_header('Content-Length',str(len(response.content)));self.end_headers();self.wfile.write(response.content)
        do_GET=handle_request
        do_PUT=handle_request
    owner.admin_http_server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    owner.admin_http_thread=threading.Thread(target=owner.admin_http_server.serve_forever,daemon=True);owner.admin_http_thread.start()
    return dict(base_url='http://127.0.0.1:'+str(owner.admin_http_server.server_port),token_file=str(credential))

async def close(owner):
    await asyncio.to_thread(owner.admin_http_server.shutdown)
    owner.admin_http_server.server_close();owner.admin_http_thread.join(timeout=2)
