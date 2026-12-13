"""Start the local course console, optionally with the offline backend."""

import argparse
import os
from pathlib import Path
import signal
from threading import Thread
import webbrowser

from course_picker.auth_manager import SeleniumAuthManager
from course_picker.config import DEFAULT_DOTENV_PATH, DEFAULT_STATE_PATH, StateStore, load_dotenv
from course_picker.mock_sjtu import MockAuthManager, MockSJTUClient
from course_picker.picker_engine import PickerEngine
from course_picker.sjtu_client import LiveSJTUClient
from course_picker.web_server import CoursePickerWebServer


def _load_dotenv(path=DEFAULT_DOTENV_PATH):
    """读取项目根目录的 .env（若存在），不覆盖已存在的环境变量。"""
    load_dotenv(path)


def main(argv=None):
    _load_dotenv()
    args = argparse.ArgumentParser(description='SJTU 选课与捡课控制台')
    args.add_argument('--host', default='127.0.0.1', help='本机回环地址')
    args.add_argument('--port', type=int, default=8765)
    args.add_argument('--mock', action='store_true', help='使用离线模拟教务系统')
    args.add_argument('--no-browser', action='store_true', help='不自动打开网页')
    args.add_argument('--state-file', type=Path, default=DEFAULT_STATE_PATH)
    options = args.parse_args(argv)
    if not 0 <= options.port <= 65535:
        args.error('端口应在 0–65535 之间')
    client = MockSJTUClient() if options.mock else LiveSJTUClient()
    manager = MockAuthManager(client) if options.mock else SeleniumAuthManager(client, dotenv_path=DEFAULT_DOTENV_PATH)
    engine = PickerEngine(client, manager, StateStore(options.state_file), is_mock=options.mock)
    try:
        server = CoursePickerWebServer(engine, options.host, options.port)
    except (OSError, ValueError):
        engine.close()
        args.exit(1, '无法监听：请使用本机 IPv4 回环地址并检查端口是否已被占用。\n')

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    prior = signal.signal(signal.SIGTERM, interrupt)
    url = f'http://{options.host}:{server.server_port}'
    print(f'{"MOCK 演练" if options.mock else "LIVE 真实模式"} · {url}', flush=True)
    try:
        if not options.no_browser and options.port:
            Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        signal.signal(signal.SIGTERM, prior)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
