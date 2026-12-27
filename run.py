"""启动入口：python run.py [--host 0.0.0.0] [--port 8765] [--no-browser]"""

import argparse
import socket
import threading
import webbrowser

import uvicorn

from app.main import app as fastapi_app


def _pick_port(host: str, port: int) -> int:
    for candidate in range(port, port + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host if host != "0.0.0.0" else "0.0.0.0", candidate))
                return candidate
            except OSError:
                continue
    return port


def main() -> None:
    parser = argparse.ArgumentParser(description="K3Cloud 报表助手")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0（局域网可访问）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args()

    port = _pick_port(args.host, args.port)
    local_url = f"http://127.0.0.1:{port}"

    print("=" * 60)
    print("K3Cloud 报表助手 正在启动")
    print(f"  本机访问：{local_url}")
    if args.host == "0.0.0.0":
        print(f"  局域网访问：http://<本机IP>:{port}")
    print("=" * 60)

    if not args.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(local_url)).start()

    uvicorn.run(fastapi_app, host=args.host, port=port, log_level="info")


if __name__ == "__main__":
    main()
