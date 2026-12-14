from __future__ import annotations

import argparse
import sys


def _configure_stdio_utf8() -> None:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf):
                try:
                    reconf(encoding="utf-8")
                except Exception:
                    pass


def _safe_print(text: str, *, file=None) -> None:
    target = sys.stdout if file is None else file
    try:
        print(text, file=target)
    except UnicodeEncodeError:
        enc = getattr(target, "encoding", None) or "ascii"
        safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, file=target)


def main() -> None:
    _configure_stdio_utf8()
    parser = argparse.ArgumentParser(description="FunPay Analytics MVP CLI")
    subparsers = parser.add_subparsers(dest="command")

    # init-db
    subparsers.add_parser("init-db", help="Инициализировать базу данных")

    # import-own-orders
    import_parser = subparsers.add_parser(
        "import-own-orders", help="Импортировать собственные заказы из сохраненного HTML/MHTML"
    )
    import_parser.add_argument("--html", required=True, help="Путь к файлу")
    import_parser.add_argument("--allow-partial", action="store_true", help="Пропускать невалидные строки")

    # import-seller-json
    import_json_parser = subparsers.add_parser(
        "import-seller-json", help="Импортировать seller_snapshot_v2 (JSON) в базу данных"
    )
    import_json_parser.add_argument("--file", required=True, help="Путь к JSON файлу")

    # import-profile
    import_profile_parser = subparsers.add_parser("import-profile", help="Импортировать профиль продавца из HTML файла")
    import_profile_parser.add_argument("--html", required=True, help="Путь к HTML файлу профиля")
    import_profile_parser.add_argument(
        "--observed-at",
        default=None,
        help="ISO-8601 время сбора снимка (по умолчанию время изменения файла, при повторном импорте дата фиксирована)",
    )

    args = parser.parse_args()

    if args.command == "init-db":
        try:
            from funpay_analytics.storage.db import init_db

            init_db()
            _safe_print("База данных успешно инициализирована.")
        except Exception as e:
            _safe_print(f"Ошибка инициализации базы данных: {e}", file=sys.stderr)
            sys.exit(1)
    elif args.command == "import-own-orders":
        try:
            import funpay_analytics.normalize.extract_own_orders as extractor

            result = extractor.import_orders_with_details(args.html, allow_partial=args.allow_partial)
            _safe_print(result.message())
            if result.errors and result.accepted == 0:
                sys.exit(1)
        except Exception as e:
            _safe_print(f"Ошибка импорта: {e}", file=sys.stderr)
            sys.exit(1)
    elif args.command == "import-seller-json":
        try:
            import funpay_analytics.harvest.json_importer as json_importer

            snapshot_id = json_importer.import_seller_json(args.file)
            _safe_print(f"Успешно импортирован snapshot ID {snapshot_id}")
        except Exception as e:
            _safe_print(f"Ошибка импорта JSON: {e}", file=sys.stderr)
            sys.exit(1)
    elif args.command == "import-profile":
        try:
            import funpay_analytics.harvest.profile_harvester as profile_harvester

            if args.observed_at is not None:
                seller_id, lots_count = profile_harvester.import_profile_from_file(
                    args.html, observed_at=args.observed_at
                )
            else:
                seller_id, lots_count = profile_harvester.import_profile_from_file(args.html)
            _safe_print(f"Успешно импортирован профиль продавца {seller_id}, обновлено {lots_count} лотов.")
        except Exception as e:
            _safe_print(f"Ошибка импорта профиля: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
