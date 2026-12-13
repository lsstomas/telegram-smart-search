import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from tgsearch import promo_delivery, promo_menu, watch
from tgsearch.models import Message


def user_alert(label, ceiling, **filters):
    return promo_menu.Alert(1, f"custom:{label.lower()}", label, ceiling, 0, json.dumps(filters))


def offers(text, alert, kind="channel"):
    message = Message("Offers", 1, None, text, link="https://t.me/offers/1")
    return list(watch.promo_matches(message, kind, [(alert, watch.profile_for_alert(alert))]))


def test_fresh_state_has_no_alerts_and_no_built_in_products():
    with sqlite3.connect(":memory:") as db:
        db.executescript(promo_delivery.SCHEMA)
        promo_menu.init(db)
        assert promo_menu.alerts(db) == []
    for name in ("PROFILE", "PHONE_LABELS", "RAM_LABELS", "match_offer", "classify_phone"):
        assert not hasattr(watch, name)


@pytest.mark.parametrize(
    ("text", "matches"),
    [
        ("Air Fryer Mondial 4L\nR$ 399,90 no Pix", True),
        ("Fritadeira airfryer mondial 4 litros\nR$ 399,90 no Pix", False),  # words are the rule
        ("Air fryer Mondial 4L\nR$ 450,01 no Pix", False),  # above the ceiling
        ("Air fryer Mondial 4L\nR$ 440,00 no Pix\nFrete: R$ 20,00", False),  # freight counts
        ("Air fryer Mondial 4L usada\nR$ 200,00 no Pix", False),  # block_used is on by default
    ],
)
def test_alert_is_the_users_words_and_ceiling(text, matches):
    assert bool(offers(text, user_alert("Air fryer Mondial", 45000))) is matches


def test_user_filters_aliases_exclude_include_and_min_price():
    alert = user_alert(
        "Parafusadeira TB-21PX",
        12000,
        aliases=["tb21px"],
        exclude=["bateria avulsa"],
        include=["21v"],
        min_price=5000,
    )
    good = "Furadeira The Black Tools TB21PX 21V\nPor R$ 99,90 no Pix\nhttps://s.shopee.com.br/1"
    assert [o.price for o in offers(good, alert)] == [9990]
    assert offers(good.replace("21V", "18V"), alert) == []  # include word missing
    assert offers(good + "\nbateria avulsa", alert) == []  # excluded word
    assert offers(good.replace("99,90", "39,90"), alert) == []  # under the minimum price


def test_poll_cursor_queues_only_new_matching_posts():
    class Client:
        messages = [SimpleNamespace(id=10, message="Air fryer Mondial\nR$ 300,00 no Pix")]

        async def get_entity(self, chat):
            return SimpleNamespace(id=12, broadcast=True, username="offers")

        async def get_messages(self, entity, *, limit):
            return self.messages[-limit:]

        async def iter_messages(self, entity, *, min_id, reverse):
            assert reverse
            for item in self.messages:
                if item.id > min_id:
                    yield item

    client = Client()
    with sqlite3.connect(":memory:") as db:
        db.executescript(watch.SCHEMA)
        db.executescript(promo_delivery.SCHEMA)
        promo_menu.init(db)
        with db:
            db.execute(
                "INSERT INTO promo_alerts (product, label, ceiling) VALUES (?, ?, ?)",
                ("custom:air fryer mondial", "Air fryer Mondial", 45000),
            )
        asyncio.run(watch.scan(client, db, ["@offers"]))  # first run only sets the cursor
        assert not db.execute("SELECT * FROM promo_outbox").fetchall()
        client.messages.append(SimpleNamespace(id=11, message="Air fryer Mondial\nR$ 380 no Pix"))
        client.messages.append(SimpleNamespace(id=12, message="Geladeira Brastemp\nR$ 300"))
        asyncio.run(watch.scan(client, db, ["@offers"]))
        assert db.execute("SELECT last_id FROM cursors").fetchone() == (12,)
        assert len(db.execute("SELECT * FROM promo_outbox").fetchall()) == 1


WINDFREE = {
    "aliases": ["wind free 12", "windfree 12k"],
    "exclude": ["9000", "9.000", "18000", "18.000", "24000", "24.000"],
    "include": ["quente"],
    "min_price": 100000,
}

TWO_PRODUCTS = (
    "🔥 Ar Condicionado em Oferta\n\n"
    "🎟 Cupom: AQUITEMCUPOM\n\n"
    " Hisense Inverter Eco Plus R-32 12.000 Btus Frio 220V - R$ 1369\n"
    "(12x s/ Juros)\n"
    "https://amzn.to/4erzjPQ\n\n"
    " Samsung Inverter WindFree AI Pro 12000 BTUs Quente e Frio 220V - R$ 1699 (Pix)\n"
    "https://amzn.to/4vcWsw9"
)


def test_multi_product_post_is_priced_by_the_alerts_own_block():
    found = offers(TWO_PRODUCTS, user_alert("Windfree 12", 200000, **WINDFREE))
    assert [(o.price, o.buy_url) for o in found] == [(169900, "https://amzn.to/4vcWsw9")]
    assert found[0].coupons == ["AQUITEMCUPOM"]  # the shared header still counts
    # Under a R$ 1.600 ceiling the Hisense price no longer sneaks the Samsung through.
    assert offers(TWO_PRODUCTS, user_alert("Windfree 12", 160000, **WINDFREE)) == []
    # The other product's block is still its own offer for an alert about it.
    hisense = offers(TWO_PRODUCTS, user_alert("Hisense Eco Plus", 150000))
    assert [(o.price, o.buy_url) for o in hisense] == [(136900, "https://amzn.to/4erzjPQ")]


def test_other_products_words_do_not_trigger_this_alerts_blocks():
    text = TWO_PRODUCTS.replace("Hisense Inverter Eco Plus R-32 12.000", "Hisense 18.000")
    assert [o.price for o in offers(text, user_alert("Windfree 12", 200000, **WINDFREE))] == [
        169900
    ]


def test_raffle_prize_is_not_the_price():
    text = (
        "O EL NINO NÃO VAI PERDOAR\n\n"
        "❄️ Ar-condicionado Samsung Inverter Windfree Ai Pro 12.000 Btus Quente e Frio\n\n"
        "🔥 POR 2.161,08 no Pix\n"
        "🎟 CUPOM: LIVREHOJE\n\n"
        "⭐Anúncio | Mercado Livre\n"
        "🔗 https://meli.la/2Nvpg3h\n\n"
        "🔗 Cadastre-se e convide um amigo pra concorrer a R$1.000: "
        "https://promo.clubekotas.com.br/ABlackDoClube"
    )
    found = offers(text, user_alert("Windfree 12", 300000, **WINDFREE))
    assert [o.price for o in found] == [216108]
    assert offers(text, user_alert("Windfree 12", 160000, **WINDFREE)) == []


def test_price_with_invisible_character_inside_currency_is_read():
    text = (
        "⚡️Ar Condicionado Split Samsung Windfree Ai Pro 12.000 Btus Frio!\n\n"
        "🎟️ Use o cupom: OFERTAHOJE\n"
        "💰 De R​$ 3.072,00 por R​$ 2.050,00\n"
        "🔗https://meli.la/33QncLd"
    )
    assert [o.price for o in offers(text, user_alert("Windfree 12", 300000))] == [205000]


def test_products_split_by_separator_lines_are_priced_separately():
    text = (
        "Ar Condicionado Split LG Dual Inverter AI Voice 12.000 BTU/h Quente e Frio \n\n"
        "🔥 R$ 1.999 no PIX\n"
        "🎟 Cupom: BOANOITE - resgate no anúncio\n\n"
        "🛒 https://www.amazon.com.br/dp/B0GNC5YF67\n\n"
        "_________\n\n"
        "Ar Condicionado Split Inverter Samsung WindFree AI Pro 12000 BTUs Quente e Frio \n\n"
        "🔥 R$ 1.599 no PIX\n"
        "🎟 Cupom: BOANOITE - resgate no anúncio\n\n"
        "🛒 https://www.amazon.com.br/dp/B0GZSHX2YG"
    )
    found = offers(text, user_alert("Windfree 12", 200000))
    assert [(o.price, o.buy_url) for o in found] == [
        (159900, "https://www.amazon.com.br/dp/B0GZSHX2YG")
    ]
    lg = offers(text, user_alert("LG Dual", 250000))
    assert [o.price for o in lg] == [199900]


@pytest.mark.parametrize(
    ("text", "price"),
    [
        # "pra ganhar R$100" is the coupon's value, not the card's price.
        (
            "Placa de Vídeo RTX 5060 8GB\n💲 Valor: R$2.667,91 no Pix\n"
            "👉 Digite o cupom LINK pra ganhar R$100\nhttps://loja.example/a",
            266791,
        ),
        # "R$ 1.000 OFFFFFF!!!" is a discount, however many Fs.
        ("Placa de Vídeo RTX 5060 8GB\n# R$ 1.000 OFFFFFF!!!!\nhttps://loja.example/b", None),
        # "R$ 300,00 Parcelado" without the number of installments is not a price to compare.
        ("RTX 5060 Twin X2 8GB\n💵 R$ 300,00 Parcelado\nhttps://loja.example/c", None),
        # An installment count stated after "parcelado" still reads as installments.
        ("RTX 5060 Twin X2 8GB\n💵 R$ 2.400,00 parcelado em 10x\nhttps://loja.example/d", 240000),
    ],
)
def test_coupon_values_discounts_and_uncounted_installments_are_not_prices(text, price):
    found = offers(text, user_alert("RTX 5060", 300000))
    assert (found[0].price if found else None) == price
