"""Integration tests for ImportService, ExportService, and AppServices."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from funpay_parser.config import Settings
from funpay_parser.domain.models import CategoryData, ParsedLot, ParsedReview, ScrapedSeller
from funpay_parser.services.container import AppServices


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        data_dir=data_dir,
        db_path=data_dir / "funpay_parser.sqlite3",
        raw_dir=data_dir / "raw",
        logs_dir=data_dir / "logs",
        proxies_file=tmp_path / "proxies.txt",
    )


def test_import_service_profile_html_and_own_orders(tmp_path: Path) -> None:
    services = AppServices.from_settings(_make_settings(tmp_path))

    with pytest.raises(FileNotFoundError):
        services.import_service.import_profile_html_file(tmp_path / "missing.html")
    with pytest.raises(FileNotFoundError):
        services.import_service.import_own_orders_file(tmp_path / "missing.mhtml")

    profile_html = tmp_path / "profile.html"
    profile_html.write_text(
        """<!DOCTYPE html>
        <html>
          <head><link rel="canonical" href="https://funpay.com/users/555/"></head>
          <body data-app-data='{"userId":0,"locale":"ru"}'>
            <header>
              <a class="dropdown-toggle menu-item-currencies">₽</a>
              <a class="dropdown-toggle menu-item-langs"><i class="menu-icon icon-lang-ru"></i></a>
            </header>
            <div class="profile-header">
              <h1 class="mb40"><span class="mr4">RealSeller</span></h1>
              <div class="avatar-photo" style="background-image: url(x)"></div>
              <div class="param-item"><div>Регистрация</div><div>1 января 2024<br>1 год</div></div>
              <span class="media-user-status">Онлайн</span>
            </div>
            <div class="mb20">
              <div class="offer">
                <div class="offer-list-title"><a href="https://funpay.com/lots/1/">Items</a></div>
                <a class="tc-item" href="https://funpay.com/lots/offer?id=10">
                  <div class="tc-desc"><div class="tc-desc-text">Item 10</div></div>
                  <div class="tc-price" data-s="100">100 ₽</div>
                </a>
              </div>
            </div>
          </body>
        </html>""",
        encoding="utf-8",
    )
    prof_res = services.import_service.import_profile_html_file(
        profile_html,
        observed_at="2026-12-01T10:00:00Z",
    )
    assert prof_res.seller_id == 555
    assert prof_res.lots_count == 1

    orders_html = tmp_path / "orders.html"
    orders_html.write_text(
        """<html><body>
          <a class="tc-item">
            <div class="tc-order">#ORD99</div>
            <div class="order-desc"><div>Gems</div><div>Brawl</div></div>
            <div class="tc-seller-sum">250 ₽</div>
          </a>
        </body></html>""",
        encoding="utf-8",
    )
    orders_res = services.import_service.import_own_orders_file(orders_html)
    assert orders_res.accepted == 1
    assert orders_res.snapshot_id is not None


def test_export_service_json_and_csv(tmp_path: Path) -> None:
    services = AppServices.from_settings(_make_settings(tmp_path))
    services.db.init_schema()

    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    lot = ParsedLot(lot_id=9001, section_name="Steam", title="Topup", price_minor=10000)
    rev = ParsedReview(category_name="Steam", price_minor=10000, rating=5, text="great", date_text="today")
    services.sellers_repo.save_scraped_seller(
        ScrapedSeller(
            seller_id=77,
            username="ExportSeller",
            collected_at_utc=t0,
            currency="RUB",
            total_reviews=1,
            rating=5.0,
            categories=(CategoryData(name="Steam", reviews=(rev,), candidate_lots=(lot,)),),
            active_lots=(lot,),
        )
    )

    out_market_json = services.export_service.export_market_json(tmp_path / "exports" / "market.json")
    market_payload = json.loads(out_market_json.read_text(encoding="utf-8"))
    assert market_payload["complete_sellers_count"] == 1
    assert market_payload["complete_turnover_minor"] == 10000
    assert market_payload["categories"][0]["name"] == "Steam"

    out_market_csv = services.export_service.export_market_csv(tmp_path / "exports" / "market.csv")
    csv_lines = out_market_csv.read_text(encoding="utf-8").splitlines()
    assert csv_lines[0] == "category,seller_count,review_count,total_minor,total_major,currency"
    assert "Steam,1,1,10000,100.00,RUB" in csv_lines[1]

    out_seller_json = services.export_service.export_seller_json(77, tmp_path / "exports" / "seller_77.json")
    seller_payload = json.loads(out_seller_json.read_text(encoding="utf-8"))
    assert seller_payload["username"] == "ExportSeller"
    assert seller_payload["total_turnover_minor"] == 10000

    with pytest.raises(LookupError):
        services.export_service.export_seller_json(999999, tmp_path / "exports" / "missing.json")


def test_import_reimport_locked_date_and_export_missing_run_id_preserves_existing_file(tmp_path: Path) -> None:
    services = AppServices.from_settings(_make_settings(tmp_path))
    services.db.init_schema()

    profile_html = tmp_path / "profile_locked.html"
    profile_html.write_text(
        """<!DOCTYPE html>
        <html>
          <head><link rel="canonical" href="https://funpay.com/users/556/"></head>
          <body data-app-data='{"userId":0,"locale":"ru"}'>
            <header>
              <a class="dropdown-toggle menu-item-currencies">₽</a>
              <a class="dropdown-toggle menu-item-langs"><i class="menu-icon icon-lang-ru"></i></a>
            </header>
            <div class="profile-header">
              <h1 class="mb40"><span class="mr4">LockedDateSeller</span></h1>
              <div class="avatar-photo" style="background-image: url(x)"></div>
              <div class="param-item"><div>Регистрация</div><div>1 января 2024<br>1 год</div></div>
              <span class="media-user-status">Онлайн</span>
            </div>
            <div class="mb20">
              <div class="offer">
                <div class="offer-list-title"><a href="https://funpay.com/lots/123/">Steam</a></div>
                <a class="tc-item" href="https://funpay.com/lots/offer?id=7001">
                  <div class="tc-desc"><div class="tc-desc-text">Gift 100 RUB</div></div>
                  <div class="tc-price" data-s="100">100 ₽</div>
                </a>
              </div>
            </div>
          </body>
        </html>""",
        encoding="utf-8",
    )
    first = services.import_service.import_profile_html_file(
        profile_html,
        observed_at="2026-12-01T10:00:00Z",
    )
    second = services.import_service.import_profile_html_file(profile_html)
    assert second.snapshot_id == first.snapshot_id
    assert second.observed_at_utc == first.observed_at_utc

    existing_json = tmp_path / "existing.json"
    existing_json.write_text('{"keep": true}', encoding="utf-8")
    existing_csv = tmp_path / "existing.csv"
    existing_csv.write_text("keep,csv\n", encoding="utf-8")

    with pytest.raises(LookupError):
        services.export_service.export_market_json(existing_json, run_id=999999)
    with pytest.raises(LookupError):
        services.export_service.export_market_csv(existing_csv, run_id=999999)

    assert existing_json.read_text(encoding="utf-8") == '{"keep": true}'
    assert existing_csv.read_text(encoding="utf-8") == "keep,csv\n"
