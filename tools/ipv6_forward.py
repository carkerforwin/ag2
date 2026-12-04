"""IPv6 -> IPv4 端口转发：监听 [::]:80，转发到 127.0.0.1:80。

Windows 上 uvicorn 的 --host :: 和 --host 0.0.0.0 是两条独立监听
（IPV6_V6ONLY 默认 1）。两个 uvicorn 进程各自缓存存档，
并发请求会互相覆盖（状态分裂）。这里用用户态转发把 IPv6 流量
接到唯一一个 IPv4 uvicorn 进程上，不再依赖管理员权限配 netsh portproxy。

启动（后台）：
    uv run --python 3.12.13 python D:\ag2severs\tools\ipv6_forward.py
"""
import asyncio

TARGET_HOST = "127.0.0.1"
TARGET_PORT = 80
LISTEN_PORT = 80


async def _pipe(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _handle(reader, writer):
    try:
        r2, w2 = await asyncio.open_connection(TARGET_HOST, TARGET_PORT)
    except Exception:
        writer.close()
        return
    await asyncio.gather(_pipe(reader, w2), _pipe(r2, writer))


async def main():
    server = await asyncio.start_server(_handle, "::", LISTEN_PORT)
    print("ipv6_forward: [::]:%d -> %s:%d" % (LISTEN_PORT, TARGET_HOST, TARGET_PORT),
          flush=True)
    async with server:
        await server.serve_forever()


asyncio.run(main())
