import email
import email.policy
import json
from dataclasses import dataclass
import os
import re
from bs4 import BeautifulSoup

from funpay_analytics.core import to_price_minor
from funpay_analytics.storage.db import get_db
from funpay_analytics.storage.raw_lake import (
    compute_content_sha256,
    get_raw_snapshot_path,
    raw_snapshot_digest_lock,
    save_raw_snapshot,
    save_raw_snapshot_with_status,
)


_MAX_SQLITE_INT = (1 << 63) - 1


def _decode_html_bytes(raw_bytes: bytes, declared_charset: str | None = None) -> str:
    """Decodes HTML bytes honoring MIME or HTML meta charset declarations."""
    charset = declared_charset.strip().strip('"\'') if declared_charset else None
    if not charset:
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            charset = "utf-8-sig"
        elif raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
            charset = "utf-16"
        else:
            head_ascii = raw_bytes[:4096].decode("ascii", errors="ignore")
            meta_match = re.search(
                r'<meta[^>]+charset\s*=\s*["\']?\s*([a-zA-Z0-9._-]+)',
                head_ascii,
                re.IGNORECASE,
            )
            if meta_match:
                charset = meta_match.group(1)

    if charset:
        try:
            return raw_bytes.decode(charset, errors="strict")
        except (LookupError, UnicodeDecodeError) as exc:
            raise ValueError(f"Не удалось декодировать HTML с кодировкой {charset!r}: {exc}") from exc

    try:
        return raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError(f"HTML не является корректным UTF-8 и не содержит объявления charset: {exc}") from exc


def _extract_mhtml_html(file_path):
    with open(file_path, 'rb') as f:
        file_bytes = f.read()

    msg = email.message_from_bytes(file_bytes, policy=email.policy.default)

    start_param = msg.get_param("start")
    start_cid = start_param.strip().strip("<>") if isinstance(start_param, str) else None
    if start_cid == "":
        start_cid = None

    raw_html_parts: list[tuple[str | None, bytes, str | None]] = []
    for part in msg.walk():
        if part.get_content_type() == 'text/html':
            payload = part.get_payload(decode=True)
            if isinstance(payload, (bytes, bytearray)):
                cid_raw = part.get("Content-ID")
                cid = cid_raw.strip().strip("<>") if isinstance(cid_raw, str) else None
                raw_html_parts.append((cid, bytes(payload), part.get_content_charset()))

    has_mime_envelope = (
        msg.is_multipart()
        or msg.get_content_maintype() == "multipart"
        or start_cid is not None
        or (msg.get("MIME-Version") is not None and msg.get("Content-Type") is not None)
    )

    html_part = None
    ext = "html"
    if raw_html_parts:
        selected: tuple[bytes, str | None] | None = None
        if start_cid is not None:
            for cid, raw_bytes, charset in raw_html_parts:
                if cid == start_cid:
                    selected = (raw_bytes, charset)
                    break
            if selected is None:
                raise ValueError(f"В MHTML не найдена объявленная корневая часть start={start_cid!r}")
        else:
            _, raw_bytes, charset = raw_html_parts[0]
            selected = (raw_bytes, charset)
        html_part = _decode_html_bytes(selected[0], selected[1])
        if not html_part:
            raise ValueError("В MHTML не найдена HTML часть")
        ext = "mhtml"
    elif has_mime_envelope:
        if start_cid is not None:
            raise ValueError(f"В MHTML не найдена объявленная корневая часть start={start_cid!r}")
        raise ValueError("В MHTML не найдена HTML часть")
    else:
        # Fallback: support plain .html files
        decoded = _decode_html_bytes(file_bytes)
        if '<a class="tc-item"' in decoded or '<html' in decoded.lower():
            html_part = decoded
            ext = "html"
        else:
            raise ValueError("В MHTML не найдена HTML часть")

    soup = BeautifulSoup(html_part, 'html.parser')
    return soup, file_bytes, ext


def parse_mhtml(file_path):
    soup, file_bytes, ext = _extract_mhtml_html(file_path)
    content_sha256, compressed_path = save_raw_snapshot('own_orders', file_bytes, ext)
    return soup, content_sha256, compressed_path

_SUPPORTED_CURRENCIES = {
    "rub": "RUB",
    "rur": "RUB",
    "руб": "RUB",
    "р": "RUB",
    "usd": "USD",
    "eur": "EUR",
}

_CURRENCY_SYMBOLS = {
    "₽": "RUB",
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₴": "UAH",
    "₸": "KZT",
}


def _detect_currency(raw_text: str) -> tuple[str | None, str | None]:
    """Detect a single supported currency code or return an error description."""
    found: set[str] = set()
    for sym, code in _CURRENCY_SYMBOLS.items():
        if sym in raw_text:
            found.add(code)
    for token in re.findall(r"[a-zA-Zа-яА-ЯёЁ]+", raw_text):
        low = token.lower()
        found.add(_SUPPORTED_CURRENCIES.get(low, token.upper()))
    if not found:
        return None, "валюта не указана"
    if len(found) > 1:
        return None, f"неоднозначная валюта: {', '.join(sorted(found))}"
    code = next(iter(found))
    if code not in ("RUB", "USD", "EUR"):
        return None, f"неподдерживаемая валюта: {code}"
    return code, None


def extract_orders(soup):
    orders = []
    items = soup.find_all("a", class_="tc-item")

    for item in items:
        # Парсим ID заказа
        order_div = item.find("div", class_="tc-order")
        order_id = None
        if order_div:
            match = re.search(r'#([^\s<>()\[\],;]+)', order_div.text)
            if match:
                candidate_id = match.group(1)
                if re.fullmatch(r'[A-Za-z0-9]+', candidate_id):
                    order_id = candidate_id

        # Парсим реальную цену продавца через Decimal с поддержкой валют и разделителей
        price_div = item.find("div", class_="tc-seller-sum")
        real_price_minor = None
        currency = None
        currency_error = None
        if price_div:
            active_parts = [
                str(txt)
                for txt in price_div.strings
                if not txt.find_parent(["s", "del", "strike"])
            ]
            raw_text = " ".join(" ".join(active_parts).replace('\xa0', ' ').split()).strip()
            currency, currency_error = _detect_currency(raw_text)
            try:
                real_price_minor = to_price_minor(raw_text)
            except ValueError:
                real_price_minor = None

        # Парсим название лота и категорию
        title = None
        category = None
        desc_div = item.find("div", class_="order-desc")
        if desc_div:
            divs = desc_div.find_all("div", recursive=False)
            if len(divs) >= 1:
                title = divs[0].text.strip()
            if len(divs) >= 2:
                category = divs[1].text.strip()

        orders.append({
            "order_id": order_id,
            "title_raw": title,
            "seller_total_minor": real_price_minor,
            "currency": currency,
            "currency_error": currency_error,
            "category_text": category
        })

    return orders

def validate_orders(orders):
    errors = []
    valid: list[dict] = []
    seen_orders: dict[str, tuple[int, dict]] = {}
    conflicted_ids: set[str] = set()
    revoked_positions: set[int] = set()
    for idx, o in enumerate(orders):
        has_any_order_signal = any(
            [
                bool(o.get('order_id')),
                o.get('seller_total_minor') is not None,
                bool(o.get('currency_error')),
                bool(o.get('category_text')),
            ]
        )
        title_raw = (o.get('title_raw') or '').strip() if isinstance(o.get('title_raw'), str) else ''
        if not title_raw and not has_any_order_signal:
            continue

        missing = []
        if not o.get('order_id'):
            missing.append('order_id')
        if not title_raw:
            missing.append('title_raw')
        if o.get('seller_total_minor') is None:
            missing.append('seller_total_minor')
        if not o.get('category_text'):
            missing.append('category_text')

        if o.get('currency_error') and set(missing) <= {'seller_total_minor'}:
            errors.append(f"Заказ #{o.get('order_id', idx)}: ошибка валюты ({o['currency_error']})")
        elif missing:
            errors.append(f"Заказ #{o.get('order_id', idx)}: отсутствуют обязательные поля {missing}")
        elif 'currency' in o and not o.get('currency'):
            errors.append(f"Заказ #{o.get('order_id', idx)}: ошибка валюты (валюта не определена)")
        elif int(o['seller_total_minor']) > _MAX_SQLITE_INT:
            errors.append(f"Заказ #{o.get('order_id', idx)}: сумма выходит за пределы 64-битного целого SQLite")
        else:
            oid = str(o['order_id'])
            sig = (title_raw, int(o['seller_total_minor']), o.get('currency'), o.get('category_text'))
            if oid in conflicted_ids:
                errors.append(f"Заказ #{oid}: конфликт дублирующегося ID заказа")
                continue
            if oid in seen_orders:
                prev_pos, prev_o = seen_orders[oid]
                prev_sig = (
                    (prev_o.get('title_raw') or '').strip(),
                    int(prev_o['seller_total_minor']),
                    prev_o.get('currency'),
                    prev_o.get('category_text'),
                )
                if prev_sig != sig:
                    conflicted_ids.add(oid)
                    revoked_positions.add(prev_pos)
                    errors.append(f"Заказ #{oid}: конфликт дублирующегося ID заказа с разными данными")
                continue
            seen_orders[oid] = (len(valid), o)
            valid.append(o)

    return [o for idx_v, o in enumerate(valid) if idx_v not in revoked_positions], errors

def _has_db_own_orders_reference(content_sha256: str, *, db_opened: bool) -> bool:
    try:
        with get_db() as check_conn:
            cursor = check_conn.cursor()
            cursor.execute(
                "SELECT 1 FROM raw_snapshots WHERE source_type = 'own_orders' AND content_sha256 = ? LIMIT 1",
                (content_sha256,),
            )
            return cursor.fetchone() is not None
    except Exception:
        return db_opened


@dataclass(frozen=True)
class OrderImportResult:
    accepted: int
    errors: tuple[str, ...] = ()

    def message(self) -> str:
        if not self.errors:
            if self.accepted == 0:
                return "В файле нет заказов."
            return f"Извлечено/обновлено {self.accepted} заказов."
        details = "\n".join(self.errors[:10])
        if len(self.errors) > 10:
            details += "\n..."
        return (
            f"Извлечено/обновлено {self.accepted} заказов. "
            f"Отклонено строк: {len(self.errors)}.\n{details}"
        )


def import_orders(file_path, allow_partial=False) -> int:
    return import_orders_with_details(file_path, allow_partial=allow_partial).accepted


def import_orders_with_details(file_path, allow_partial=False) -> OrderImportResult:
    """Импортирует валидные заказы и возвращает причины отклонения строк."""
    soup, file_bytes, ext = _extract_mhtml_html(file_path)
    orders = extract_orders(soup)
    valid_orders, errors = validate_orders(orders)

    if errors and not allow_partial:
        raise ValueError(f"Найдено {len(errors)} ошибок валидации:\n" + "\n".join(errors[:10]) + ("\n..." if len(errors) > 10 else ""))

    if not valid_orders:
        return OrderImportResult(0, tuple(errors))

    parser_status = 'partial' if errors else 'success'
    metadata = json.dumps({'accepted': len(valid_orders), 'rejected': len(errors)})

    expected_sha256 = compute_content_sha256(file_bytes)
    with raw_snapshot_digest_lock('own_orders', expected_sha256):
        raw_snap_path = get_raw_snapshot_path('own_orders', file_bytes, ext)
        content_sha256, compressed_path, raw_created_by_me = save_raw_snapshot_with_status('own_orders', file_bytes, ext)
        db_opened = False

        try:
            with get_db() as conn:
                db_opened = True
                try:
                    cursor = conn.cursor()
                    # 1. Запись в Raw Layer
                    cursor.execute('''
                        INSERT INTO raw_snapshots (
                            source_type, external_id, content_sha256, compressed_path, parser_status, parser_version, metadata_json
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source_type, external_id, content_sha256) DO UPDATE SET
                        parser_status=excluded.parser_status, compressed_path=excluded.compressed_path,
                        metadata_json=excluded.metadata_json
                    ''', ('own_orders', 'file', content_sha256, compressed_path, parser_status, 'v1', metadata))

                    cursor.execute('''
                        SELECT id FROM raw_snapshots
                        WHERE source_type=? AND external_id=? AND content_sha256=?
                    ''', ('own_orders', 'file', content_sha256))
                    snapshot_row = cursor.fetchone()
                    if not snapshot_row:
                        raise Exception("Не удалось получить ID raw_snapshot")
                    snapshot_id = snapshot_row[0]

                    # 2. Запись заказов с привязкой к snapshot_id
                    inserted = 0
                    for order in valid_orders:
                        cursor.execute('''
                            INSERT INTO own_orders (
                                order_id, seller_id, title_raw, category_text, seller_total_minor, currency, raw_snapshot_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(order_id) DO UPDATE SET
                                title_raw=excluded.title_raw,
                                category_text=excluded.category_text,
                                seller_total_minor=excluded.seller_total_minor,
                                currency=excluded.currency,
                                raw_snapshot_id=excluded.raw_snapshot_id
                        ''', (
                            order['order_id'],
                            None,
                            order['title_raw'],
                            order['category_text'],
                            order['seller_total_minor'],
                            order.get('currency') or 'RUB',
                            snapshot_id
                        ))
                        inserted += 1

                    conn.commit()
                    return OrderImportResult(inserted, tuple(errors))

                except Exception:
                    conn.rollback()
                    raise
        except Exception:
            if raw_created_by_me and raw_snap_path.exists() and not _has_db_own_orders_reference(content_sha256, db_opened=db_opened):
                try:
                    raw_snap_path.unlink()
                except OSError:
                    pass
            raise

def main():
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Импорт собственных заказов FunPay")
    parser.add_argument("path", help="Путь к файлу .html или .mhtml")
    parser.add_argument("--allow-partial", action="store_true", help="Пропускать невалидные строки вместо срыва всей транзакции")
    args = parser.parse_args()

    if not os.path.exists(args.path):
        print(f"Файл не найден: {args.path}")
        sys.exit(1)

    try:
        result = import_orders_with_details(args.path, allow_partial=args.allow_partial)
        msg = result.message()
        try:
            print(msg)
        except UnicodeEncodeError:
            enc = sys.stdout.encoding or "ascii"
            print(msg.encode(enc, errors="replace").decode(enc, errors="replace"))
        if result.errors and result.accepted == 0:
            sys.exit(1)
    except Exception as e:
        err_msg = f"Критическая ошибка импорта: {e}"
        try:
            print(err_msg)
        except UnicodeEncodeError:
            enc = sys.stdout.encoding or "ascii"
            print(err_msg.encode(enc, errors="replace").decode(enc, errors="replace"))
        sys.exit(1)

if __name__ == '__main__':
    main()
