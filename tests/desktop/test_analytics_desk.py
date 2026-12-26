"""M6e analytics + revenue (PLAN §14/§17): real numbers or an honest "keine Daten / nicht verbunden"."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from ace_core.shopify import ShopStore
from ace_desktop.analytics_desk import AnalyticsDesk, AnalyticsError
from ace_desktop.reflex.analytics import parse
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import analytics as analytics_tools
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class FakeYouTube:
    def __init__(self, connected: bool = True) -> None:
        self._connected = connected

    def connected(self) -> bool:
        return self._connected

    def _auth(self) -> dict[str, str]:
        return {"Authorization": "Bearer x"}

    def _request(self, method: str, url: str, body: Any, headers: dict[str, str], timeout: float):  # noqa: ANN202
        assert "youtubeanalytics.googleapis.com" in url and "channel%3D%3DMINE" in url
        assert "startDate=2026-09-07" in url and "endDate=2026-10-04" in url  # 28 days, both ends included
        answer = {
            "columnHeaders": [
                {"name": "day"},
                {"name": "views"},
                {"name": "estimatedMinutesWatched"},
                {"name": "subscribersGained"},
            ],
            "rows": [["2026-10-01", 1000, 500, 5], ["2026-10-02", 234, 67, 3]],
        }
        return 200, {}, json.dumps(answer).encode()


@pytest.fixture
def setup(tmp_path: Path) -> Any:
    kernel = build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="analytics",
        registry=ToolRegistry(),
        home=tmp_path,
    )
    db = Database(tmp_path / "a.db")
    clock = Clock()
    shop = ShopStore(db, clock=clock)
    desk = AnalyticsDesk(kernel=kernel, db=db, shop_store=shop, youtube=FakeYouTube(), clock=clock)
    analytics_tools.register(
        kernel.registry,
        ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, analytics=desk),
    )

    class S:
        pass

    s = S()
    s.kernel, s.desk, s.shop, s.clock = kernel, desk, shop, clock  # type: ignore[attr-defined]
    return s


def _order(
    number: int, *, test: bool = False, paid: str = "PAID", total: str = "24.00", day: str = "2026-10-03"
) -> dict:
    return {
        "id": f"gid://shopify/Order/{number}",
        "name": f"#{number}",
        "createdAt": f"{day}T10:00:00Z",
        "updatedAt": f"{day}T10:00:00Z",
        "test": test,
        "displayFinancialStatus": paid,
        "displayFulfillmentStatus": "UNFULFILLED",
        "note": "",
        "currentTotalPriceSet": {"shopMoney": {"amount": total, "currencyCode": "EUR"}},
        "customer": {"displayName": "Max"},
        "_items": [],
    }


def test_no_data_is_said_honestly(setup: Any) -> None:
    window = setup.desk.revenue_window(7)
    Window.model_validate(window)
    assert window["type"] == "stats"
    assert all(f["value"] is None and f["reason"] for f in window["data"]["figures"])


def test_revenue_counts_paid_real_orders_and_own_entries(setup: Any) -> None:
    s = setup
    s.shop.upsert_orders(
        [_order(1), _order(2, test=True), _order(3, paid="PENDING"), _order(4, day="2026-09-01")],
        known_until=None,
    )
    out = s.kernel.executor.execute(
        "revenue.add",
        {"amount": "50", "source": "content"},
        ExecContext(actor="noah", correlation_id=uuid.uuid4().hex),
    )
    assert out.ok and "50" not in str(out.result)
    window = s.desk.revenue_window(7)
    Window.model_validate(window)
    series = {x["name"]: x["values"] for x in window["data"]["series"]}
    assert (
        sum(series["Shop"]) == 24.0 and sum(series["Content"]) == 50.0
    )  # test/unpaid/old orders not counted
    with pytest.raises(AnalyticsError):
        s.desk.add_income("-5", "content")
    with pytest.raises(AnalyticsError):
        s.desk.add_income("10", "content", day="2026-12-24")  # never in the future


def test_videos_real_numbers_or_not_connected(setup: Any) -> None:
    window = setup.desk.video_window(28)
    Window.model_validate(window)
    values = {f["label"]: f["value"] for f in window["data"]["figures"]}
    assert values["Aufrufe"] == 1234 and values["Neue Abonnenten"] == 8 and values["Instagram"] is None
    assert "YouTube-Daten bis 02.10." in window["title"]  # YouTube's lag is said, not hidden
    offline = AnalyticsDesk(
        kernel=setup.kernel, db=Database(":memory:"), youtube=FakeYouTube(connected=False)
    )
    figures = {f["label"]: f for f in offline.video_window()["data"]["figures"]}
    assert figures["YouTube"]["value"] is None and "nicht verbunden" in figures["YouTube"]["reason"]


@pytest.mark.parametrize(
    ("sentence", "tool", "args"),
    [
        ("Was habe ich diese Woche eingenommen?", "analytics.revenue", {"period": "week"}),
        ("Zeig mir den Umsatz vom Monat", "analytics.revenue", {"period": "month"}),
        ("Welche Videos laufen gerade?", "analytics.videos", {}),
        ("Einnahme 50 Euro Content", "revenue.add", {"amount": "50", "source": "content"}),
        ("Trag 120,50 € Websites ein", "revenue.add", {"amount": "120.50", "source": "website"}),
        ("Wie viel habe ich heute verdient?", "analytics.revenue", {"period": "today"}),
        ("Zeig mir den Umsatz", "analytics.revenue", {"days": 7}),
    ],
)
def test_reflex(sentence: str, tool: str, args: dict[str, Any]) -> None:
    call = parse(sentence)
    assert call is not None and (call.tool, call.args) == (tool, args)


@pytest.mark.parametrize(
    "sentence",
    [
        "Öffne YouTube",
        "Zeig mir den Shop",
        "Öffne die Datei Umsatz.xlsx",  # Codex: never swallow another command
        "Zeig mir den Umsatz vom September",  # an unsupported period is not guessed as 7 days
        "Schreib Klaus, welche Videos laufen gerade",
    ],
)
def test_reflex_leaves_other_sentences(sentence: str) -> None:
    assert parse(sentence) is None


def test_missing_sources_stay_visible_and_no_invented_zeros(setup: Any) -> None:
    s = setup
    s.desk.add_income("10", "content")
    no_shop = AnalyticsDesk(
        kernel=s.kernel, db=s.desk._db, youtube=FakeYouTube(connected=False), clock=s.clock
    )
    window = no_shop.revenue_window(7)
    assert (
        window["type"] == "chart" and "Shop nicht verbunden" in window["title"] and "Paper" in window["title"]
    )
    posts = {f["label"]: f for f in no_shop.video_window()["data"]["figures"]}
    assert posts["Von Ace gepostet"]["value"] is None  # no journal: no "0 Videos"


def test_empty_youtube_answer_is_no_data(setup: Any) -> None:
    from ace_desktop.analytics_desk import youtube_totals

    class Empty(FakeYouTube):
        def _request(self, method: str, url: str, body: Any, headers: dict[str, str], timeout: float):  # noqa: ANN202
            answer = {"columnHeaders": [{"name": "day"}, {"name": "views"}], "rows": []}
            return 200, {}, json.dumps(answer).encode()

    assert youtube_totals(Empty(), datetime(2026, 9, 1).date(), datetime(2026, 10, 1).date()) == {}
    figures = {
        f["label"]: f
        for f in AnalyticsDesk(kernel=setup.kernel, db=setup.desk._db, youtube=Empty()).video_window()[
            "data"
        ]["figures"]
    }
    assert figures["Aufrufe"]["value"] is None and figures["Aufrufe"]["reason"]


def test_calendar_periods_are_calendar_periods(setup: Any) -> None:
    s = setup  # Sunday, 4 October 2026
    assert len(s.desk.revenue_window(period="month")["data"]["figures"]) == 3  # no data: honest stats
    s.desk.add_income("10", "content", day="2026-10-01")
    s.desk.add_income("99", "content", day="2026-09-30")  # last month: never in "this month"
    month = s.desk.revenue_window(period="month")
    assert month["data"]["categories"][0] == "10-01" and sum(month["data"]["series"][0]["values"]) == 10.0
    week = s.desk.revenue_window(period="week")
    assert week["data"]["categories"][0] == "09-28" and len(week["data"]["categories"]) == 7


def test_foreign_currency_orders_are_said_not_dropped(setup: Any) -> None:
    s = setup
    usd = _order(7)
    usd["currentTotalPriceSet"]["shopMoney"]["currencyCode"] = "USD"
    blank = _order(8)
    blank["currentTotalPriceSet"]["shopMoney"]["currencyCode"] = ""
    s.shop.upsert_orders([usd, blank], known_until=None)
    figures = {f["label"]: f for f in s.desk.revenue_window(7)["data"]["figures"]}
    reason = figures["Shop"]["reason"]
    assert figures["Shop"]["value"] is None and "2 Shop-Bestellung" in reason and "USD" in reason
    assert "Keine bezahlten" not in reason
    s.shop.upsert_orders([_order(9)], known_until=None)
    window = s.desk.revenue_window(7)
    assert window["type"] == "chart" and "nicht in Euro" in window["title"]
    assert sum(window["data"]["series"][0]["values"]) == 24.0


def test_a_partly_refunded_order_is_said_not_counted_at_full(setup: Any) -> None:  # Codex 27.01
    s = setup
    s.shop.upsert_orders(
        [_order(10), _order(11, paid="PARTIALLY_REFUNDED", total="100.00")], known_until=None
    )
    window = s.desk.revenue_window(7)
    assert "1 teilweise erstattet" in window["title"]
    assert sum(window["data"]["series"][0]["values"]) == 24.0  # never the 100 € of the refunded one


class FakePaper:
    def __init__(self, pnl: str, count: int) -> None:
        self.result, self.since = (Decimal(pnl), count), None

    def closed_since(self, since: Any) -> Any:
        self.since = since
        return self.result


def test_the_paper_result_is_shown_beside_the_revenue_never_in_it(setup: Any) -> None:
    """Codex 6.30: the paper result is visible, labelled as a simulation, and never part of the money."""
    s = setup
    s.desk.paper = FakePaper("123.45", 3)
    empty = s.desk.revenue_window(7)
    Window.model_validate(empty)
    trading = empty["data"]["figures"][-1]
    assert trading["label"] == "Trading" and trading["value"] is None
    assert "+123.45 USDT aus 3 Trade(s), Simulation, nicht gezählt" in trading["reason"]
    s.desk.add_income("50", "content")
    window = s.desk.revenue_window(7)
    Window.model_validate(window)
    assert "Paper-Ergebnis +123.45 USDT" in window["title"]
    assert [x["name"] for x in window["data"]["series"]] == ["Content"]  # no trading series, no paper money
    assert sum(sum(x["values"]) for x in window["data"]["series"]) == 50.0
    assert s.desk.paper.since.date() == s.desk._today() - timedelta(days=6)  # the window's own 7 days
    s.desk.paper = FakePaper("0", 0)
    assert "kein geschlossener Paper-Trade" in s.desk.revenue_window(7)["title"]
