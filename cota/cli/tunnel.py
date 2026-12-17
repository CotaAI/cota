"""Optional public tunnels owned by Sanic's startup and shutdown listeners."""
import asyncio
import logging
import re
from contextlib import suppress

logger = logging.getLogger(__name__)


def _command(name, port):
    if name == 'cloudflared':
        return ['cloudflared', 'tunnel', '--url', f'http://localhost:{port}'], r'https://[a-zA-Z0-9-]+\.trycloudflare\.com'
    if name == 'ngrok':
        return ['ngrok', 'http', str(port), '--log=stdout'], r'https://[a-zA-Z0-9-]+\.ngrok(-free)?\.app'
    return [
        'ssh', '-o', 'StrictHostKeyChecking=no', '-o', 'ServerAliveInterval=30',
        '-R', f'80:localhost:{port}', 'nokey@localhost.run',
    ], r'https://[a-zA-Z0-9-]+\.lhr\.life'


async def _watch_output(app, proc, url_pattern):
    # Drain the pipe even after the first URL so the child cannot block on writes.
    pattern = re.compile(url_pattern)
    async for line in proc.stdout:
        if getattr(app.ctx, 'tunnel_url', None):
            continue
        match = pattern.search(line.decode(errors='replace'))
        if match:
            url = match.group(0)
            print("\n" + "=" * 50)
            print("  🎉  公网访问地址:")
            print(f"  🔗  {url}")
            print("  📱  启用 --chat-app 后可打开 /chat/ 聊天")
            print("=" * 50 + "\n")
            app.ctx.tunnel_url = url


def register_tunnel_listener(app, port: int, tunnel_type: str = 'localhostrun'):
    tunnel_type = tunnel_type.lower()
    if tunnel_type not in ('localhostrun', 'cloudflared', 'ngrok'):
        logger.warning("Unknown tunnel type: %s, using localhost.run", tunnel_type)
        tunnel_type = 'localhostrun'
    command, pattern = _command(tunnel_type, port)

    @app.listener('after_server_start')
    async def start_tunnel(app, loop):
        logger.info("Starting %s tunnel...", 'localhost.run' if tunnel_type == 'localhostrun' else tunnel_type)
        try:
            proc = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            app.ctx.tunnel_process = proc
            app.ctx.tunnel_watcher = asyncio.create_task(_watch_output(app, proc, pattern))
        except FileNotFoundError:
            logger.error(f"Tunnel command not found. Please install {tunnel_type}")
            logger.error("  - localhost.run: SSH (usually pre-installed)")
            logger.error("  - cloudflared: https://developers.cloudflare.com/cloudflare-one/infrastructure/tunnel/")
            logger.error("  - ngrok: https://ngrok.com/download")

    @app.listener("after_server_stop")
    async def stop_tunnel(app, loop):
        proc = getattr(app.ctx, 'tunnel_process', None)
        try:
            if proc and proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
                logger.info("Tunnel stopped")
        finally:
            watcher = getattr(app.ctx, 'tunnel_watcher', None)
            if watcher:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
