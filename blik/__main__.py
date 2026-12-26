"""Команды: python -m blik serve | worker | demo | key | stats | eval."""
import argparse
import logging
import os
import secrets
import tempfile
from datetime import timedelta
from pathlib import Path

import uvicorn

from . import config, service
from .app import create_app
from .db import connect, now
from .demo import DemoLlm, DemoMeetings, DemoSpeech, DemoTasks
from .worker import Worker


def make_speech(settings: config.Settings):
    if settings.speech.engine == "demo":
        return DemoSpeech()
    from .speech import GigaAm

    return GigaAm(settings.speech)


def make_llm(settings: config.Settings):
    if settings.llm.engine == "demo":
        return DemoLlm()
    from .llm import OpenAiLlm

    return OpenAiLlm(settings.llm)


def make_tasks(settings: config.Settings):
    if settings.bitrix.engine == "demo":
        return DemoTasks()
    from .deliver.bitrix import BitrixTasks

    return BitrixTasks(settings.bitrix)


def make_meetings(settings: config.Settings):
    if settings.calendar.engine == "demo":
        return {slug: DemoMeetings() for slug in settings.users}
    from .deliver.caldav_calendar import CaldavMeetings

    return {
        slug: CaldavMeetings(settings.calendar.url, u.calendar_login, u.calendar_password, u.calendar_name)
        for slug, u in settings.users.items()
    }


def make_worker(settings: config.Settings, sessions) -> Worker:
    return Worker(settings, sessions, make_speech(settings), make_llm(settings), make_tasks(settings), make_meetings(settings))


def make_web(settings: config.Settings, sessions, background=None):
    llm, tasks, meetings = make_llm(settings), make_tasks(settings), make_meetings(settings)
    probes = {
        "llm": llm.healthy, "bitrix": tasks.healthy,
        "calendar": lambda: all(target.healthy() for target in meetings.values()),
    }
    return create_app(settings, sessions, probes, tasks, background)


def demo_settings(folder: Path) -> config.Settings:
    return config.Settings.model_validate({
        "app": {"secret": secrets.token_hex(32), "database_url": f"sqlite:///{folder / 'blik.db'}",
                "data_dir": str(folder), "https": False},
        "users": {"demo": {"name": "Пример", "bitrix_id": 1}},
    })


def main() -> None:
    parser = argparse.ArgumentParser(prog="blik")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="сервер: приём заметок и экраны")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    commands.add_parser("worker", help="обработчик: распознавание, разбор, отправка")
    demo = commands.add_parser("demo", help="всё сразу на имитациях, без настроек")
    demo.add_argument("--port", type=int, default=8000)
    key = commands.add_parser("key", help="выдать ключ телефона или отозвать")
    key.add_argument("user")
    key.add_argument("--label", default="iPhone")
    key.add_argument("--revoke", action="store_true", help="отозвать все ключи с этой подписью")
    stats = commands.add_parser("stats", help="числа для условий готовности версии")
    stats.add_argument("--days", type=int, default=14)
    evaluate = commands.add_parser("eval", help="прогнать проверочный набор")
    evaluate.add_argument("file", type=Path)
    args = parser.parse_args()

    logging.basicConfig(level=os.environ.get("BLIK_LOG", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.command == "demo":
        folder = Path(tempfile.mkdtemp(prefix="blik-demo-"))
        settings = demo_settings(folder)
        sessions = connect(settings.app.database_url)
        with sessions.begin() as db:
            phone_key = service.new_key(db, settings, "demo", "demo")
        print(f"\nОткройте http://127.0.0.1:{args.port} и войдите с ключом:\n{phone_key}\n", flush=True)
        uvicorn.run(make_web(settings, sessions, make_worker(settings, sessions)), port=args.port, log_level="warning")
        return

    settings = config.load()
    if args.command == "eval":
        from .evaluate import run

        run(args.file, make_llm(settings), make_speech(settings))
        return

    sessions = connect(settings.app.database_url)
    if args.command == "serve":
        uvicorn.run(make_web(settings, sessions), host=args.host, port=args.port, proxy_headers=True)
    elif args.command == "worker":
        make_worker(settings, sessions).run_forever()
    elif args.command == "key":
        with sessions.begin() as db:
            if args.revoke:
                count = service.revoke_keys(db, args.user, args.label)
                print(f"Отозвано ключей: {count}")
            else:
                raw = service.new_key(db, settings, args.user, args.label)
                print(f"Ключ для {args.user} ({args.label}). Он показывается один раз:\n{raw}")
    elif args.command == "stats":
        with sessions.begin() as db:
            service.sync_users(db, settings)
            for slug, user_id in service.user_ids(db).items():
                n = service.stats(db, user_id, now() - timedelta(days=args.days))
                share = f"{n['untouched'] / n['confirmed']:.0%}" if n["confirmed"] else "нет данных"
                print(f"{slug}: заметок {n['notes']}, не прочитано {n['lost']}; подтверждено карточек {n['confirmed']}, "
                      f"из них без правок {share}; отклонено {n['rejected']}, ошибок отправки {n['errors']}")


if __name__ == "__main__":
    main()
