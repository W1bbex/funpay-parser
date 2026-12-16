import pytest
import asyncio
from parser import parse_profile, get_review_interval, is_candidate
from unittest.mock import patch, MagicMock
from decimal import Decimal

class MockResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        pass

class MockSession:
    def __init__(self, get_responses, post_responses):
        self.get_responses = get_responses
        self.post_responses = post_responses
        self.post_call_count = 0

    async def get(self, url, headers=None, **kwargs):
        return self.get_responses.get(url, MockResponse(""))

    async def post(self, url, data=None, headers=None, **kwargs):
        if self.post_call_count < len(self.post_responses):
            resp = self.post_responses[self.post_call_count]
            self.post_call_count += 1
            return resp
        return MockResponse("")

def test_intervals():
    assert get_review_interval(20) == (Decimal('15'), Decimal('25'))
    assert get_review_interval(100) == (Decimal('95'), Decimal('150'))
    assert get_review_interval(200) == (Decimal('150'), Decimal('250'))
    assert get_review_interval(1000) == (Decimal('950'), Decimal('1500'))
    assert get_review_interval(2000) == (Decimal('1500'), Decimal('2500'))
    assert get_review_interval(15) is None

def test_is_candidate():
    lower, upper = get_review_interval(1000)
    # Лот за 1 ₽ должен подходить (q = 950 -> цена = 950 < 1500)
    assert is_candidate(1.0, lower, upper) is True
    # Лот за 2000 ₽ не должен подходить для 1000
    assert is_candidate(2000.0, lower, upper) is False

def test_parser_normal_filter():
    asyncio.run(run_test_normal_filter())

def test_parser_disable_filter():
    asyncio.run(run_test_disable_filter())

def test_parser_pagination():
    asyncio.run(run_test_pagination())

@patch("parser.ReviewsParser")
async def run_test_normal_filter(mock_reviews_parser_class):
    html_profile = """
    <span class="mr4">TestSeller</span>
    <div class="mb20">
        <div class="offer">
            <div class="offer-list-title">Каналы Telegram</div>
            <a href="https://funpay.com/lots/offer?id=111" class="tc-item">
                <div class="tc-desc">Канал 1</div>
                <div class="tc-price">1.00 <span class="rub">₽</span></div>
                <div class="tc-amount">99 шт.</div>
            </a>
            <a href="https://funpay.com/lots/offer?id=222" class="tc-item">
                <div class="tc-desc">Канал 2</div>
                <div class="tc-price">10.00 <span class="rub">₽</span></div>
            </a>
            <a href="https://funpay.com/lots/offer?id=333" class="tc-item">
                <div class="tc-desc">Канал 3</div>
                <div class="tc-price">189.99 <span class="rub">₽</span></div>
            </a>
        </div>
        <div class="offer">
            <div class="offer-list-title">Услуги Telegram</div>
            <a href="https://funpay.com/lots/offer?id=444" class="tc-item">
                <div class="tc-desc">Канал 4</div>
                <div class="tc-price">500.0 <span class="rub">₽</span></div>
            </a>
            <a href="https://funpay.com/lots/offer?id=555" class="tc-item">
                <div class="tc-desc">Канал 5</div>
                <div class="tc-price">1000.0 <span class="rub">₽</span></div>
            </a>
            <a href="https://funpay.com/lots/offer?id=BAD" class="tc-item">
                <div class="tc-desc">Канал Без Цены</div>
            </a>
            <a href="https://funpay.com/lots/offer" class="tc-item">
                <div class="tc-desc">Канал Без ID</div>
                <div class="tc-price">10.0 <span class="rub">₽</span></div>
            </a>
        </div>
    </div>
    """

    session = MockSession(
        get_responses={"https://funpay.com/users/999/": MockResponse(html_profile)},
        post_responses=[]
    )

    mock_batch = MagicMock()
    mock_batch.user_id = "999"
    mock_batch.next_review_id = None

    # Отзывы 20, 200, 300
    r1 = MagicMock(); r1.category_str = "Telegram"; r1.order_total.value = 20.0
    r1.date_text = "Месяц назад"; r1.rating = 5; r1.text = "1"; r1.reply = None

    r2 = MagicMock(); r2.category_str = "Telegram"; r2.order_total.value = 200.0
    r2.date_text = "Месяц назад"; r2.rating = 5; r2.text = "2"; r2.reply = None

    r3 = MagicMock(); r3.category_str = "Telegram"; r3.order_total.value = 300.0
    r3.date_text = "Месяц назад"; r3.rating = 5; r3.text = "3"; r3.reply = None

    mock_batch.reviews = [r1, r2, r3]

    mock_instance = MagicMock()
    mock_instance.parse.return_value = mock_batch
    mock_reviews_parser_class.return_value = mock_instance

    res = await parse_profile(session, "999")

    assert res['schema_version'] == 2
    cats = res['categories']
    assert "Telegram" in cats
    cat = cats["Telegram"]

    lots = cat['candidate_lots']
    ids = [l['id'] for l in lots]

    # 1, 10, 189.99 pass. 500, 1000 fail.
    # Bad ID "0" or "" or Bad price "0" shouldn't be here
    assert "111" in ids
    assert "222" in ids
    assert "333" in ids
    assert "444" not in ids
    assert "555" not in ids

    assert "BAD" not in ids
    assert "0" not in ids
    assert "" not in ids

    # Check stock number vs null
    lot_111 = next(l for l in lots if l['id'] == "111")
    assert lot_111['stock'] == 99
    lot_222 = next(l for l in lots if l['id'] == "222")
    assert lot_222['stock'] is None

@patch("parser.ReviewsParser")
async def run_test_disable_filter(mock_reviews_parser_class):
    html_profile = """
    <span class="mr4">TestSeller</span>
    <div class="mb20">
        <div class="offer">
            <div class="offer-list-title">Каналы Telegram</div>
            <a href="https://funpay.com/lots/offer?id=444" class="tc-item">
                <div class="tc-desc">Канал 4</div>
                <div class="tc-price">500.0 <span class="rub">₽</span></div>
            </a>
            <a href="https://funpay.com/lots/offer?id=555" class="tc-item">
                <div class="tc-desc">Канал 5</div>
                <div class="tc-price">1000.0 <span class="rub">₽</span></div>
            </a>
        </div>
    </div>
    """

    session = MockSession(
        get_responses={"https://funpay.com/users/999/": MockResponse(html_profile)},
        post_responses=[]
    )

    mock_batch = MagicMock()
    mock_batch.user_id = "999"
    mock_batch.next_review_id = None

    # Отзыв без валидной цены (0.0) отключает фильтр по суммам
    r1 = MagicMock(); r1.category_str = "Telegram"; r1.order_total.value = 0.0
    r1.date_text = "Месяц назад"; r1.rating = 5; r1.text = "1"; r1.reply = None

    mock_batch.reviews = [r1]

    mock_instance = MagicMock()
    mock_instance.parse.return_value = mock_batch
    mock_reviews_parser_class.return_value = mock_instance

    res = await parse_profile(session, "999")

    cats = res['categories']
    assert "Telegram" in cats
    cat = cats["Telegram"]
    assert cat["lot_filter_status"] == "unfiltered_no_valid_prices"

    lots = cat['candidate_lots']
    ids = [l['id'] for l in lots]

    # Filter is disabled, so both 500 and 1000 should pass!
    assert "444" in ids
    assert "555" in ids

@patch("parser.asyncio.sleep")
@patch("parser.ReviewsParser")
async def run_test_pagination(mock_reviews_parser_class, mock_sleep):
    html_profile = """<span class="mr4">TestSeller</span>"""

    session = MockSession(
        get_responses={"https://funpay.com/users/999/": MockResponse(html_profile)},
        post_responses=[MockResponse("post1")]
    )

    mock_batch1 = MagicMock()
    mock_batch1.user_id = "999"
    mock_batch1.next_review_id = "12345"

    r1 = MagicMock(); r1.category_str = "Steam"; r1.order_total.value = 100.0
    r1.date_text = "Месяц назад"; r1.rating = 5; r1.text = "1"; r1.reply = "Ответ 1"

    mock_batch1.reviews = [r1]

    mock_batch2 = MagicMock()
    mock_batch2.user_id = "999"
    mock_batch2.next_review_id = None

    r2 = MagicMock(); r2.category_str = "Steam"; r2.order_total.value = 200.0
    r2.date_text = "Год назад"; r2.rating = None; r2.text = "2"; r2.reply = None

    mock_batch2.reviews = [r2]

    mock_instance1 = MagicMock()
    mock_instance1.parse.return_value = mock_batch1

    mock_instance2 = MagicMock()
    mock_instance2.parse.return_value = mock_batch2

    mock_reviews_parser_class.side_effect = [mock_instance1, mock_instance2]

    res = await parse_profile(session, "999")

    assert res['total_reviews'] == 2
    reviews = res['categories']["Steam"]["reviews"]
    assert len(reviews) == 2
    assert reviews[0]['reply'] == "Ответ 1"

    # Rating null is preserved, not replaced by 5
    assert reviews[1]['rating'] is None
    # Date "Год назад" is saved
    assert reviews[1]['date'] == "Год назад"

    assert session.post_call_count == 1

@patch("parser.ReviewsParser")
@pytest.mark.parametrize("max_reviews, first_page_size", [(1, 1), (10, 25)])
def test_parser_limits_first_page_and_skips_pagination(mock_reviews_parser_class, max_reviews, first_page_size):
    async def run():
        html_profile = """
        <html><body>
        <span class="mr4">TestSeller</span>
        </body></html>
        """
        session = MockSession(
            get_responses={"https://funpay.com/users/999/": MockResponse(html_profile)},
            post_responses=[MockResponse("post1"), MockResponse("post2")]
        )
        mock_batch1 = MagicMock()
        mock_batch1.user_id = "999"
        mock_batch1.next_review_id = "111"
        r1 = MagicMock(); r1.category_str = "Steam"; r1.order_total.value = 100.0
        r1.date_text = "Сегодня"; r1.rating = 5; r1.text = "1"; r1.reply = None
        mock_batch1.reviews = [r1] * first_page_size

        mock_batch2 = MagicMock()
        mock_batch2.user_id = "999"
        mock_batch2.next_review_id = "222"
        r2 = MagicMock(); r2.category_str = "Steam"; r2.order_total.value = 200.0
        r2.date_text = "Вчера"; r2.rating = 5; r2.text = "2"; r2.reply = None
        mock_batch2.reviews = [r2]

        mock_batch3 = MagicMock()
        mock_batch3.user_id = "999"
        mock_batch3.next_review_id = None
        r3 = MagicMock(); r3.category_str = "Steam"; r3.order_total.value = 300.0
        r3.date_text = "Месяц назад"; r3.rating = 5; r3.text = "3"; r3.reply = None
        mock_batch3.reviews = [r3]

        m1 = MagicMock(); m1.parse.return_value = mock_batch1
        m2 = MagicMock(); m2.parse.return_value = mock_batch2
        m3 = MagicMock(); m3.parse.return_value = mock_batch3
        mock_reviews_parser_class.side_effect = [m1, m2, m3]

        res = await parse_profile(session, "999", max_reviews=max_reviews)
        assert res["total_reviews"] == max_reviews
        assert len(res["categories"]["Steam"]["reviews"]) == max_reviews
        assert session.post_call_count == 0
        mock_reviews_parser_class.assert_called_once()

    asyncio.run(run())


def test_direct_package_imports_and_domain_functions():
    from funpay_analytics.parser.lot_filter import (
        get_review_interval,
        is_candidate,
        parse_lot_price,
    )
    from funpay_analytics.scraper.client import FUNPAY_COOKIES, get_smart_delay

    assert FUNPAY_COOKIES["cy"] == "rub"
    assert get_review_interval(100.0) == (Decimal("95"), Decimal("150"))
    assert is_candidate(50.0, Decimal("95"), Decimal("150")) is True
    assert is_candidate(200.0, Decimal("95"), Decimal("150")) is False
    assert parse_lot_price(None) == 0.0

    delay = get_smart_delay(is_proxy=True)
    assert 0.5 <= delay <= 2.5


def test_match_and_filter_lots_keeps_valid_intervals_when_some_reviews_lack_buckets():
    from funpay_analytics.parser.lot_filter import match_and_filter_lots

    lots = [
        {"id": "1", "section": "Steam", "price": 120.0, "title": "Matching"},
        {"id": "2", "section": "Steam", "price": 5000.0, "title": "TooExpensive"},
        {"id": "3", "section": "Valorant", "price": 5000.0, "title": "OnlyFallback"},
    ]
    categories_reviews = {
        "Steam": [
            {"price": 100.0, "date": "today"},
            {"price": 0.0, "date": "today"},
        ],
        "Valorant": [
            {"price": 0.0, "date": "today"},
        ],
    }

    result = match_and_filter_lots(lots, categories_reviews)
    assert [lot["id"] for lot in result["Steam"]["candidate_lots"]] == ["1"]
    assert [lot["id"] for lot in result["Valorant"]["candidate_lots"]] == ["3"]


def test_reviews_parser_realistic_funpay_html_fixture_end_to_end():
    from funpayparsers.parsers.reviews_parser import ReviewsParser
    from funpay_analytics.scraper.client import parse_profile

    page1_html = """
    <html>
      <body>
        <span class="mr4">OfflineSeller</span>
        <div class="mb20">
          <div class="offer">
            <div class="offer-list-title">Steam, Пополнение баланса</div>
            <a href="https://funpay.com/lots/offer?id=7001" class="tc-item">
              <div class="tc-desc">Пополнение 180 руб</div>
              <div class="tc-price">180.00 <span class="rub">₽</span></div>
              <div class="tc-amount">15 шт.</div>
            </a>
            <a href="https://funpay.com/lots/offer?id=7002" class="tc-item">
              <div class="tc-desc">VIP лот</div>
              <div class="tc-price">9000.00 <span class="rub">₽</span></div>
            </a>
          </div>
        </div>
        <div class="reviews-list">
          <div class="review-container">
            <div class="review-item">
              <div class="review-item-row">
                <div class="review-item-user">
                  <div class="avatar-photo"><img src="https://funpay.com/img/avatar1.png" alt=""></div>
                  <div class="media-user-name"><a href="https://funpay.com/users/1001/">BuyerOne</a></div>
                </div>
                <div class="review-item-rating">
                  <div class="rating"><div class="rating5"></div></div>
                </div>
                <div class="review-item-date">Сегодня, 14:20</div>
                <div class="review-item-order"><a href="https://funpay.com/orders/AB12CD34/">Заказ #AB12CD34</a></div>
                <div class="review-item-detail">Steam, Пополнение баланса, 200 ₽</div>
              </div>
              <div class="review-item-text">Быстро и четко, спасибо!</div>
              <div class="review-compiled-reply"><div>Обращайтесь еще!</div></div>
            </div>
          </div>
          <input type="hidden" name="user_id" value="888">
          <input type="hidden" name="filter" value="">
          <input type="hidden" name="continue" value="cursor_page_2">
        </div>
      </body>
    </html>
    """

    page2_html = """
    <div class="reviews-list">
      <div class="review-container">
        <div class="review-item">
          <div class="review-item-row">
            <div class="review-item-user">
              <div class="avatar-photo"><img src="https://funpay.com/img/avatar2.png" alt=""></div>
            </div>
            <div class="review-item-date">Вчера</div>
            <div class="review-item-detail">Telegram, Каналы, 1 200.50 ₽</div>
          </div>
          <div class="review-item-text">Все прошло хорошо</div>
        </div>
      </div>
      <input type="hidden" name="user_id" value="888">
      <input type="hidden" name="filter" value="">
    </div>
    """

    # Direct ReviewsParser parsing of realistic HTML card + pagination cursor
    parsed_page1 = ReviewsParser(page1_html).parse()
    assert parsed_page1.user_id == 888
    assert parsed_page1.next_review_id == "cursor_page_2"
    assert len(parsed_page1.reviews) == 1
    first = parsed_page1.reviews[0]
    assert first.category_str == "Steam, Пополнение баланса"
    assert first.order_total is not None and float(first.order_total.value) == 200.0
    assert first.rating == 5
    assert first.date_text == "Сегодня, 14:20"
    assert first.text == "Быстро и четко, спасибо!"
    assert first.reply == "Обращайтесь еще!"
    assert first.order_id == "AB12CD34"

    # End-to-end parse_profile with real ReviewsParser across two offline HTML pages
    session = MockSession(
        get_responses={"https://funpay.com/users/888/": MockResponse(page1_html)},
        post_responses=[MockResponse(page2_html)],
    )
    with patch("funpay_analytics.scraper.client.asyncio.sleep", return_value=None):
        res = asyncio.run(parse_profile(session, "888", reviews_parser_cls=ReviewsParser))

    assert res is not None
    assert res["username"] == "OfflineSeller"
    assert res["total_reviews"] == 2
    assert session.post_call_count == 1
    steam_cat = res["categories"]["Steam, Пополнение баланса"]
    assert len(steam_cat["reviews"]) == 1
    assert steam_cat["reviews"][0]["price"] == 200.0
    assert [lot["id"] for lot in steam_cat["candidate_lots"]] == ["7001"]
    tg_cat = res["categories"]["Telegram, Каналы"]
    assert tg_cat["reviews"][0]["price"] == 1200.5
    assert tg_cat["reviews"][0]["rating"] is None
    assert tg_cat["reviews"][0]["date"] == "Вчера"
    assert tg_cat["reviews"][0]["text"] == "Все прошло хорошо"


def test_lot_filter_strict_ids_currency_dedup_and_exact_category():
    from bs4 import BeautifulSoup

    from funpay_analytics.parser.lot_filter import extract_profile_lots, match_and_filter_lots

    html = """
    <div class="mb20">
      <div class="mb20">
        <div class="offer">
          <div class="offer-list-title">GTA</div>
          <a class="tc-item" href="/lots/offer?id=101"><div class="tc-desc">Exact GTA</div><div class="tc-price">100 ₽</div></a>
          <a class="tc-item" href="/lots/offer?node_id=29"><div class="tc-desc">Fake Node</div><div class="tc-price">100 ₽</div></a>
          <a class="tc-item" href="/lots/offer?id=20invalid"><div class="tc-desc">Bad ID</div><div class="tc-price">100 ₽</div></a>
          <a class="tc-item" href="/lots/offer?id=0"><div class="tc-desc">Zero ID</div><div class="tc-price">100 ₽</div></a>
          <a class="tc-item" href="/lots/offer?id=202"><div class="tc-desc">USD Lot</div><div class="tc-price">200 $</div></a>
        </div>
      </div>
    </div>
    """
    lots = extract_profile_lots(BeautifulSoup(html, "html.parser"), "55")
    assert [lot["id"] for lot in lots] == ["101"]

    matched = match_and_filter_lots(
        lots,
        {
            "GTA+": [{"price": 100.0, "date": "today"}],
            "GTA": [{"price": 100.0, "date": "today"}],
        },
    )
    assert [lot["id"] for lot in matched["GTA"]["candidate_lots"]] == ["101"]
    assert matched["GTA+"]["candidate_lots"] == []


def test_parse_profile_preserves_nbsp_decimal_rejects_foreign_currency_and_dedups_orders():
    from funpayparsers.parsers.reviews_parser import ReviewsParser
    from funpay_analytics.scraper.client import parse_profile

    page1 = """
    <html><body>
      <span class="mr4">Seller</span>
      <div class="reviews-list">
        <div class="review-container">
          <div class="review-item-user"><div class="media-user-name"><a href="https://funpay.com/users/1/">B1</a></div><img src="x"/></div>
          <div class="review-item-date">Сегодня</div>
          <div class="review-item-order"><a href="/orders/ORD1/">Заказ #ORD1</a></div>
          <div class="review-item-text">One</div>
          <div class="review-item-detail">Steam, 1\xa0200 ₽</div>
        </div>
        <div class="review-container">
          <div class="review-item-user"><div class="media-user-name"><a href="https://funpay.com/users/2/">B2</a></div><img src="x"/></div>
          <div class="review-item-date">Вчера</div>
          <div class="review-item-text">Two</div>
          <div class="review-item-detail">Steam, 150,50 ₽</div>
        </div>
        <input type="hidden" name="user_id" value="321">
        <input type="hidden" name="continue" value="c2">
      </div>
    </body></html>
    """
    page2_dup = """
    <div class="reviews-list">
      <div class="review-container">
        <div class="review-item-user"><div class="media-user-name"><a href="https://funpay.com/users/1/">B1</a></div><img src="x"/></div>
        <div class="review-item-date">Сегодня</div>
        <div class="review-item-order"><a href="/orders/ORD1/">Заказ #ORD1</a></div>
        <div class="review-item-text">One</div>
        <div class="review-item-detail">Steam, 1\xa0200 ₽</div>
      </div>
      <input type="hidden" name="user_id" value="321">
    </div>
    """
    session = MockSession({"https://funpay.com/users/321/": MockResponse(page1)}, [MockResponse(page2_dup)])
    with patch("funpay_analytics.scraper.client.asyncio.sleep", return_value=None):
        res = asyncio.run(parse_profile(session, "321", reviews_parser_cls=ReviewsParser))
    assert res is not None
    # Empty new-orders page 2 after cursor counts as truncated, and ORD1 is deduplicated cleanly
    assert res["status"] == "partial"
    assert res["pagination_truncated"] is True
    assert res["total_reviews"] == 2
    prices = [r["price"] for r in res["categories"]["Steam"]["reviews"]]
    assert prices == [1200.0, 150.5]

    # Foreign currency review is rejected rather than saved as RUB
    usd_html = page1.replace("1\xa0200 ₽", "200 $").replace('<input type="hidden" name="continue" value="c2">', "")
    usd_session = MockSession({"https://funpay.com/users/321/": MockResponse(usd_html)}, [])
    assert asyncio.run(parse_profile(usd_session, "321", reviews_parser_cls=ReviewsParser)) is None

    # Mismatched seller ID on profile page or page 2 is rejected
    wrong_session = MockSession({"https://funpay.com/users/999/": MockResponse(page1)}, [])
    assert asyncio.run(parse_profile(wrong_session, "999", reviews_parser_cls=ReviewsParser)) is None
    wrong_p2 = page2_dup.replace('value="321"', 'value="888"')
    session_p2 = MockSession({"https://funpay.com/users/321/": MockResponse(page1)}, [MockResponse(wrong_p2)])
    with patch("funpay_analytics.scraper.client.asyncio.sleep", return_value=None):
        assert asyncio.run(parse_profile(session_p2, "321", reviews_parser_cls=ReviewsParser)) is None


def test_match_and_filter_lots_handles_unbucketed_exact_and_mixed_amounts():
    from funpay_analytics.parser.lot_filter import match_and_filter_lots

    lots = [
        {"id": "exact", "section": "Steam", "price": 263.45, "text": "Exact"},
        {"id": "bucket_hit", "section": "Steam", "price": 120.0, "text": "Bucket"},
        {"id": "over", "section": "Steam", "price": 10301.0, "text": "Overpriced"},
        {"id": "divisor", "section": "Steam", "price": 5.0, "text": "SmallDivisor"},
    ]

    only_exact = match_and_filter_lots(lots, {"Steam": [{"price": 263.45, "date": "today"}]})
    assert [lot["id"] for lot in only_exact["Steam"]["candidate_lots"]] == ["exact"]
    assert only_exact["Steam"]["lot_filter_status"] == "filtered_exact"

    mixed = match_and_filter_lots(
        lots,
        {"Steam": [{"price": 263.45, "date": "today"}, {"price": 100.0, "date": "today"}]},
    )
    assert [lot["id"] for lot in mixed["Steam"]["candidate_lots"]] == ["exact", "bucket_hit", "divisor"]
    assert mixed["Steam"]["lot_filter_status"] == "filtered_mixed"

    exact_divisor = match_and_filter_lots(lots, {"Steam": [{"price": 15.0, "date": "today"}]})
    assert [lot["id"] for lot in exact_divisor["Steam"]["candidate_lots"]] == ["divisor"]
    assert exact_divisor["Steam"]["lot_filter_status"] == "filtered_exact"


def test_match_and_filter_lots_deduplicates_intervals_and_parse_profile_offloads_to_thread():
    import time
    from funpayparsers.parsers.reviews_parser import ReviewsParser
    from funpay_analytics.parser.lot_filter import match_and_filter_lots
    from funpay_analytics.scraper.client import parse_profile

    lots = [{"id": str(i), "section": "Steam", "price": 150.0, "text": f"Lot {i}"} for i in range(100)]
    reviews = [{"price": 100.0, "date": "today"} for _ in range(10_000)]

    t0 = time.perf_counter()
    result = match_and_filter_lots(lots, {"Steam": reviews})
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5
    assert len(result["Steam"]["reviews"]) == 10_000
    assert result["Steam"]["candidate_lots"] == []

    profile_html = """
    <html><body>
      <span class="mr4">Seller</span>
      <div class="reviews-list">
        <div class="review-container">
          <div class="review-item-user"><div class="media-user-name"><a href="https://funpay.com/users/1/">B1</a></div><img src="x"/></div>
          <div class="review-item-date">Сегодня</div>
          <div class="review-item-text">One</div>
          <div class="review-item-detail">Steam, 100 ₽</div>
        </div>
        <input type="hidden" name="user_id" value="321">
      </div>
    </body></html>
    """

    def slow_filter(all_lots, cats_reviews):
        time.sleep(0.08)
        return match_and_filter_lots(all_lots, cats_reviews)

    async def run_concurrent_check():
        ticks = 0

        async def ticker():
            nonlocal ticks
            for _ in range(4):
                await asyncio.sleep(0.01)
                ticks += 1

        session = MockSession({"https://funpay.com/users/321/": MockResponse(profile_html)}, [])
        with patch("funpay_analytics.scraper.client.match_and_filter_lots", side_effect=slow_filter):
            parse_task = asyncio.create_task(parse_profile(session, "321", reviews_parser_cls=ReviewsParser))
            ticker_task = asyncio.create_task(ticker())
            res, _ = await asyncio.gather(parse_task, ticker_task)
        return res, ticks

    res, ticks = asyncio.run(run_concurrent_check())
    assert res is not None
    assert ticks == 4

