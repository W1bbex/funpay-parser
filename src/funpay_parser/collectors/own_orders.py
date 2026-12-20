"""Pure MHTML/HTML parser and validator for FunPay own seller orders."""

from __future__ import annotations

import email
import email.policy
import re
from dataclasses import dataclass

from bs4 import BeautifulSoup

from funpay_parser.collectors.protocols import OwnOrdersParseResult
from funpay_parser.domain.models import ParsedOwnOrder
from funpay_parser.domain.money import to_price_minor

_MAX_SQLITE_INT = (1 << 63) - 1

_SUPPORTED_ORDER_CURRENCIES: dict[str, str] = {
    "rub": "RUB",
    "rur": "RUB",
    "руб": "RUB",
    "р": "RUB",
    "usd": "USD",
    "eur": "EUR",
}

_CURRENCY_SYMBOLS: dict[str, str] = {
    "₽": "RUB",
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₴": "UAH",
    "₸": "KZT",
}


@dataclass(frozen=True, slots=True)
class _RawOrderRow:
    order_id: str | None
    title_raw: str | None
    seller_total_minor: int | None
    currency: str | None
    currency_error: str | None
    category_text: str | None


def _decode_html_bytes(raw_bytes: bytes, declared_charset: str | None = None) -> str:
    """Decode HTML bytes honoring MIME or HTML meta charset declarations strictly."""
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


def _extract_mime_html_parts(msg: email.message.Message) -> list[tuple[str | None, bytes, str | None]]:
    raw_html_parts: list[tuple[str | None, bytes, str | None]] = []
    for part in msg.walk():
        if part.get_content_type() != "text/html":
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, (bytes, bytearray)):
            continue
        cid_raw = part.get("Content-ID")
        cid = cid_raw.strip().strip("<>") if isinstance(cid_raw, str) else None
        raw_html_parts.append((cid, bytes(payload), part.get_content_charset()))
    return raw_html_parts


def _select_mhtml_part(
    raw_html_parts: list[tuple[str | None, bytes, str | None]],
    start_cid: str | None,
) -> tuple[bytes, str | None]:
    if start_cid is None:
        _, part_bytes, charset = raw_html_parts[0]
        return part_bytes, charset
    for cid, part_bytes, charset in raw_html_parts:
        if cid == start_cid:
            return part_bytes, charset
    raise ValueError(f"В MHTML не найдена объявленная корневая часть start={start_cid!r}")


def extract_html_from_capture(raw_bytes: bytes) -> tuple[BeautifulSoup, str]:
    """Extract BeautifulSoup and canonical source extension ('mhtml' or 'html') from raw bytes."""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)

    start_param = msg.get_param("start")
    start_cid = start_param.strip().strip("<>") if isinstance(start_param, str) else None
    if start_cid == "":
        start_cid = None

    raw_html_parts = _extract_mime_html_parts(msg)
    has_mime_envelope = (
        msg.is_multipart()
        or msg.get_content_maintype() == "multipart"
        or start_cid is not None
        or (msg.get("MIME-Version") is not None and msg.get("Content-Type") is not None)
    )

    if raw_html_parts:
        part_bytes, charset = _select_mhtml_part(raw_html_parts, start_cid)
        html_part = _decode_html_bytes(part_bytes, charset)
        if not html_part:
            raise ValueError("В MHTML не найдена HTML часть")
        return BeautifulSoup(html_part, "html.parser"), "mhtml"

    if has_mime_envelope:
        if start_cid is not None:
            raise ValueError(f"В MHTML не найдена объявленная корневая часть start={start_cid!r}")
        raise ValueError("В MHTML не найдена HTML часть")

    decoded = _decode_html_bytes(raw_bytes)
    if '<a class="tc-item"' in decoded or "<html" in decoded.lower():
        return BeautifulSoup(decoded, "html.parser"), "html"
    raise ValueError("В MHTML не найдена HTML часть")


def _detect_currency(raw_text: str) -> tuple[str | None, str | None]:
    found: set[str] = set()
    for sym, code in _CURRENCY_SYMBOLS.items():
        if sym in raw_text:
            found.add(code)
    for token in re.findall(r"[a-zA-Zа-яА-ЯёЁ]+", raw_text):
        low = token.lower()
        found.add(_SUPPORTED_ORDER_CURRENCIES.get(low, token.upper()))
    if not found:
        return None, "валюта не указана"
    if len(found) > 1:
        return None, f"неоднозначная валюта: {', '.join(sorted(found))}"
    code = next(iter(found))
    if code not in ("RUB", "USD", "EUR"):
        return None, f"неподдерживаемая валюта: {code}"
    return code, None


def _extract_raw_orders(soup: BeautifulSoup) -> list[_RawOrderRow]:
    orders: list[_RawOrderRow] = []
    for item in soup.find_all("a", class_="tc-item"):
        order_div = item.find("div", class_="tc-order")
        order_id: str | None = None
        if order_div is not None:
            match = re.search(r"#([^\s<>()\[\],;]+)", order_div.text)
            if match:
                candidate_id = match.group(1)
                if re.fullmatch(r"[A-Za-z0-9]+", candidate_id):
                    order_id = candidate_id

        price_div = item.find("div", class_="tc-seller-sum")
        real_price_minor: int | None = None
        currency: str | None = None
        currency_error: str | None = None
        if price_div is not None:
            active_parts = [
                str(txt)
                for txt in price_div.strings
                if not txt.find_parent(["s", "del", "strike"])
            ]
            raw_text = " ".join(" ".join(active_parts).replace("\xa0", " ").split()).strip()
            currency, currency_error = _detect_currency(raw_text)
            try:
                real_price_minor = to_price_minor(raw_text)
            except ValueError:
                real_price_minor = None

        title: str | None = None
        category: str | None = None
        desc_div = item.find("div", class_="order-desc")
        if desc_div is not None:
            divs = desc_div.find_all("div", recursive=False)
            if len(divs) >= 1:
                title = divs[0].text.strip()
            if len(divs) >= 2:
                category = divs[1].text.strip()

        orders.append(
            _RawOrderRow(
                order_id=order_id,
                title_raw=title,
                seller_total_minor=real_price_minor,
                currency=currency,
                currency_error=currency_error,
                category_text=category,
            )
        )
    return orders


def _validate_single_order_row(idx: int, row: _RawOrderRow) -> tuple[ParsedOwnOrder | None, str | None]:
    has_signal = any(
        (
            bool(row.order_id),
            row.seller_total_minor is not None,
            bool(row.currency_error),
            bool(row.category_text),
        )
    )
    title_clean = (row.title_raw or "").strip()
    if not title_clean and not has_signal:
        return None, None

    missing: list[str] = [
        name
        for name, present in (
            ("order_id", bool(row.order_id)),
            ("title_raw", bool(title_clean)),
            ("seller_total_minor", row.seller_total_minor is not None),
            ("category_text", bool((row.category_text or "").strip())),
        )
        if not present
    ]
    oid_label = row.order_id if row.order_id is not None else str(idx)
    if row.currency_error and set(missing) <= {"seller_total_minor"}:
        return None, f"Заказ #{oid_label}: ошибка валюты ({row.currency_error})"
    if missing:
        return None, f"Заказ #{oid_label}: отсутствуют обязательные поля {missing}"
    if not row.currency:
        return None, f"Заказ #{oid_label}: ошибка валюты (валюта не определена)"
    assert row.order_id is not None
    assert row.seller_total_minor is not None
    assert row.category_text is not None
    if row.seller_total_minor > _MAX_SQLITE_INT:
        return None, f"Заказ #{oid_label}: сумма выходит за пределы 64-битного целого SQLite"
    return (
        ParsedOwnOrder(
            order_id=row.order_id,
            title_raw=title_clean,
            category_text=row.category_text.strip(),
            seller_total_minor=row.seller_total_minor,
            currency=row.currency,
        ),
        None,
    )


def _validate_raw_orders(raw_orders: list[_RawOrderRow]) -> tuple[tuple[ParsedOwnOrder, ...], tuple[str, ...]]:
    errors: list[str] = []
    valid: list[ParsedOwnOrder] = []
    seen_orders: dict[str, tuple[int, ParsedOwnOrder]] = {}
    conflicted_ids: set[str] = set()
    revoked_positions: set[int] = set()

    for idx, row in enumerate(raw_orders):
        candidate, err = _validate_single_order_row(idx, row)
        if err is not None:
            errors.append(err)
            continue
        if candidate is None:
            continue
        if candidate.order_id in conflicted_ids:
            errors.append(f"Заказ #{candidate.order_id}: конфликт дублирующегося ID заказа")
            continue
        if candidate.order_id in seen_orders:
            prev_pos, prev_order = seen_orders[candidate.order_id]
            if prev_order != candidate:
                conflicted_ids.add(candidate.order_id)
                revoked_positions.add(prev_pos)
                errors.append(
                    f"Заказ #{candidate.order_id}: конфликт дублирующегося ID заказа с разными данными"
                )
            continue

        seen_orders[candidate.order_id] = (len(valid), candidate)
        valid.append(candidate)

    accepted = tuple(order for pos, order in enumerate(valid) if pos not in revoked_positions)
    return accepted, tuple(errors)


def parse_own_orders_bytes(raw_bytes: bytes, *, allow_partial: bool = False) -> OwnOrdersParseResult:
    """Parse and validate own seller orders from MHTML/HTML capture bytes."""
    soup, ext = extract_html_from_capture(raw_bytes)
    raw_orders = _extract_raw_orders(soup)
    accepted, errors = _validate_raw_orders(raw_orders)

    if errors and not allow_partial:
        preview = "\n".join(errors[:10]) + ("\n..." if len(errors) > 10 else "")
        raise ValueError(f"Найдено {len(errors)} ошибок валидации:\n{preview}")

    return OwnOrdersParseResult(
        orders=accepted,
        errors=errors,
        source_extension=ext,
    )


__all__ = ["extract_html_from_capture", "parse_own_orders_bytes"]
