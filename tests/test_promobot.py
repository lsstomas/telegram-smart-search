import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from tgsearch import promo_delivery, promo_history, promo_menu, watch
from tgsearch.models import Message
from tgsearch.textutil import normalize

# Alerts a user would create in the bot menu: no product rule comes from code.
USER_ALERTS = (
    ("RX 7600", 170000),
    ("RX 7600 XT", 170000),
    ("iPhone 17e 256", 370000),
    ("iPhone 17 256", 480000),
)


def add_user_alerts(db):
    with db:
        for label, ceiling in USER_ALERTS:
            db.execute(
                "INSERT INTO promo_alerts (product, label, ceiling) VALUES (?, ?, ?)",
                ("custom:" + normalize(label), label, ceiling),
            )


def by_label(db, label):
    return next(a for a in promo_menu.alerts(db) if a.label == label)


class FakeBot:
    chat_id = 123

    def __init__(self):
        self.messages = []
        self.options = []

    def message(self, text, *, message_id=None, **options):
        self.messages.append((text, message_id))
        self.options.append(options)
        return {"message_id": message_id or len(self.messages)}

    def call(self, method, **options):
        pass


class PromoBotTests(unittest.TestCase):
    def setUp(self):
        self._ai_patch = mock.patch.dict(
            os.environ, {"TGSEARCH_DISABLE_AI": "1", "NTFY_ENABLED": "0"}
        )
        self._ai_patch.start()
        self.addCleanup(self._ai_patch.stop)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(promo_delivery.SCHEMA)
        promo_menu.init(self.db)
        add_user_alerts(self.db)
        self.bot = FakeBot()
        self.offer = promo_delivery.Offer(
            "rx7600:store:GPU100",
            "RX 7600",
            "kabum",
            139900,
            ["R$ 1.399,00 no Pix"],
            ["GPU100"],
            3000,
            "https://example.com/produto",
            {"https://t.me/loja/1": "Canal A"},
            seller="Loja Oficial",
            payment_method="Pix",
            installments="10× de R$ 149,90 sem juros · R$ 1.499,00",
        )

    def accept(self, timestamp, post, **changes):
        offer = replace(self.offer, posts={f"https://t.me/loja/{post}": f"Canal {post}"}, **changes)
        with self.db:
            promo_delivery.deliver_offer(self.db, self.bot, offer, timestamp)

    def test_edits_restart_the_hour_and_reposts_require_fresh_links(self):
        self.accept(0, 1)
        self.accept(3000, 2)
        self.accept(3900, 3)
        self.accept(8000, 3)
        self.accept(8000, 4)
        self.assertEqual([row[1] for row in self.bot.messages], [None, 1, 1, None])
        self.assertIn("Canal 1", self.bot.messages[2][0])
        self.assertIn("Canal 3", self.bot.messages[2][0])

    def test_price_drop_and_freight_change_send_new_alerts(self):
        self.accept(0, 1)
        self.accept(10, 2, price=139000)
        self.accept(20, 3, price=138900, payments=["R$ 1.389,00 no Pix"])
        self.accept(30, 4, price=138900, shipping=None, payments=["R$ 1.389,00 no Pix"])
        self.accept(40, 5, price=138900, shipping=0, payments=["R$ 1.389,00 no Pix"])
        self.assertEqual([row[1] for row in self.bot.messages], [None, None, 2, None])
        self.assertIn("caiu R$ 10,00", self.bot.messages[1][0])
        self.assertIn("Frete grátis", self.bot.messages[3][0])

    def test_repost_after_hour_with_different_price_and_restock_and_seller_info(self):
        self.accept(0, 1, seller="Vendedor A")
        # Different seller only -> edits existing notice within 1h, does not trigger new alert
        self.accept(100, 2, seller="Vendedor B")
        # Confirmed restock within 1h -> triggers new alert
        self.accept(200, 3, restocked=True)
        # Second channel posting same restock within 1h -> edits the restock message
        self.accept(300, 4, restocked=True)
        # After 1h, fresh post even at slightly different qualifying price -> new alert
        self.accept(4500, 5, price=140500, restocked=False)
        # Reprocessing post 5 even with big price drop -> ignored
        self.accept(4600, 5, price=120000, restocked=False)
        self.assertEqual([row[1] for row in self.bot.messages], [None, 1, None, 3, None])
        self.assertIn("voltou", self.bot.messages[2][0])

    def test_render_has_button_and_separate_lines_for_fields(self):
        self.accept(0, 1)
        text = self.bot.messages[0][0]
        opts = self.bot.options[0]
        self.assertIn("KaBuM", text)
        self.assertIn("Vendido por: Loja Oficial", text)
        self.assertIn("Preço: <b>R$ 1.399,00</b>", text)
        self.assertIn("Pagamento: Pix", text)
        self.assertIn("Parcelas: 10× de R$ 149,90 sem juros", text)
        self.assertIn("Cupom: <code>GPU100</code>", text)
        self.assertIn("Frete R$ 30,00", text)
        self.assertEqual(
            opts["reply_markup"],
            {"inline_keyboard": [[{"text": "Abrir oferta", "url": "https://example.com/produto"}]]},
        )

    def test_menu_creates_edits_pauses_reactivates_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite3"
            with sqlite3.connect(db_path) as db1:
                promo_menu.init(db1)

                def message(text):
                    promo_menu.handle(
                        db1,
                        self.bot,
                        {"message": {"chat": {"type": "private", "id": 123}, "text": text}},
                    )

                promo_menu.handle_action(db1, self.bot, "new", 1)
                message("Air fryer")
                message("450,00")
                promo_menu.handle_action(db1, self.bot, "confirm", 2)
                alert = promo_menu.alerts(db1)[-1]
                self.assertEqual(
                    (alert.label, alert.ceiling, alert.paused), ("Air fryer", 45000, 0)
                )
                promo_menu.handle_action(db1, self.bot, f"cap:{alert.id}", 3)
                message("399,90")
                promo_menu.handle_action(db1, self.bot, f"toggle:{alert.id}:1", 4)
                db1.commit()
                self.assertEqual(len(promo_menu.alerts(db1, active_only=True)), 0)
                promo_menu.handle_action(db1, self.bot, f"toggle:{alert.id}:0", 5)
                db1.commit()

            # Reopen SQLite as if service restarted
            with sqlite3.connect(db_path) as db2:
                promo_menu.init(db2)
                all_alerts = promo_menu.alerts(db2)
                self.assertEqual(len(all_alerts), 1)
                saved = all_alerts[-1]
                self.assertEqual(
                    (saved.label, saved.ceiling, saved.paused), ("Air fryer", 39990, 0)
                )

    def test_offer_reads_payment_without_using_shipping_as_product_price(self):
        post = Message(
            "Canal",
            1,
            None,
            "Placa de vídeo RX 7600\nR$ 1.399,00 no Pix\n10x de R$ 149,90 sem juros\n"
            "Cupom GPU100\nFrete de R$ 30,00\nVendido por Kabum Oficial\n"
            "https://www.kabum.com.br/produto/123",
            link="https://t.me/loja/1",
        )
        alert = promo_menu.alerts(self.db)[0]
        (offer,) = watch.promo_matches(post, "channel", [(alert, watch.profile_for_alert(alert))])
        self.assertEqual((offer.price, offer.shipping), (139900, 3000))
        self.assertEqual(offer.payment_method, "Pix")
        self.assertIn("10× de R$ 149,90 sem juros", offer.installments)
        self.assertTrue(any("10× de R$ 149,90 sem juros" in p for p in offer.payments))
        self.assertEqual(offer.coupons, ["GPU100"])
        self.assertEqual(offer.seller, "Kabum Oficial")
        self.assertEqual(watch.promo_shipping("Frete grátis para CEPs selecionados"), None)
        self.assertEqual(watch.promo_shipping("Frete a calcular no checkout"), None)

    def test_different_store_and_coupon_produce_distinct_keys(self):
        alert = promo_menu.alerts(self.db)[0]
        p1 = Message(
            "Canal A",
            1,
            None,
            "Placa de vídeo RX 7600\nR$ 1.399,00 no Pix\nCupom AAAA\nhttps://www.kabum.com.br/p/1",
            link="https://t.me/a/1",
        )
        p2 = Message(
            "Canal B",
            2,
            None,
            "Placa de vídeo RX 7600\nR$ 1.399,00 no Pix\nCupom BBBB\nhttps://www.kabum.com.br/p/1",
            link="https://t.me/b/2",
        )
        p3 = Message(
            "Canal C",
            3,
            None,
            "Placa de vídeo RX 7600\nR$ 1.399,00 no Pix\nCupom AAAA\nhttps://www.pichau.com.br/p/1",
            link="https://t.me/c/3",
        )
        (o1,) = watch.promo_matches(p1, "channel", [(alert, watch.profile_for_alert(alert))])
        (o2,) = watch.promo_matches(p2, "channel", [(alert, watch.profile_for_alert(alert))])
        (o3,) = watch.promo_matches(p3, "channel", [(alert, watch.profile_for_alert(alert))])
        self.assertEqual(len({o1.key, o2.key, o3.key}), 3)

    def test_fresh_install_starts_without_personal_defaults(self):
        with sqlite3.connect(":memory:") as fresh_db:
            promo_menu.init(fresh_db)
            self.assertEqual(promo_menu.alerts(fresh_db), [])
            promo_menu.handle_action(fresh_db, self.bot, "list", 1)
            self.assertIn("ainda não tem alertas", self.bot.messages[-1][0])

    def test_real_iphone_17_without_lacrado_matches_and_dedupes(self):
        alert = by_label(self.db, "iPhone 17 256")
        post = Message(
            "Show de Ofertas 2.0",
            196564,
            None,
            "É PRA COMPRAAAAAAA AGORAAAAAAA!\n\n"
            "iPhone 17 256 GB 8 GB Preto | Mercado Livre\n\n"
            "🔥Por: R$\u00a04.399,00\n\n"
            "🎟 Use o cupom: MADRUXPTMANA\n\n"
            "Link: https://meli.la/1rjr5ei",
            link="https://t.me/showofertas2/196564",
        )
        (offer,) = watch.promo_matches(post, "channel", [(alert, watch.profile_for_alert(alert))])
        self.assertEqual(offer.title, "iPhone 17 256")
        self.assertEqual(offer.store, "mercadolivre")
        self.assertEqual(offer.price, 439900)
        self.assertEqual(offer.coupons, ["MADRUXPTMANA"])
        self.assertEqual(offer.buy_url, "https://meli.la/1rjr5ei")

    def test_zero_width_brand_bare_por_price_and_link_amazon(self):
        alert = by_label(self.db, "iPhone 17e 256")
        p1 = Message(
            "Crowman",
            1,
            None,
            "Ap\u2060ple iPh\u2060one 17e 256GB Rosa\n"
            "De R$ 7.299 por R$ 3.650 no Pix\n"
            "Use o Cupom: 7CJMELI + ELETRO300\n"
            "https://link.amazon/B00001",
            link="https://t.me/crowman/1",
        )
        (o1,) = watch.promo_matches(p1, "channel", [(alert, watch.profile_for_alert(alert))])
        self.assertEqual(o1.store, "amazon")
        self.assertEqual(o1.price, 365000)
        self.assertEqual(o1.coupons, ["7CJMELI", "ELETRO300"])

        p2 = Message(
            "Promos",
            2,
            None,
            "Apple iPhone 17e 256gb rosa\n"
            "❌ DE: 4999,00\n"
            "✅ POR: 3650,00 🔥\n"
            "https://meli.la/abc123",
            link="https://t.me/promos/2",
        )
        (o2,) = watch.promo_matches(p2, "channel", [(alert, watch.profile_for_alert(alert))])
        self.assertEqual(o2.store, "mercadolivre")
        self.assertEqual(o2.price, 365000)

        used = Message(
            "Promos",
            3,
            None,
            "iPhone 17 256 GB seminovo vitrine\nPor R$ 3.500,00\nhttps://meli.la/used",
            link="https://t.me/promos/3",
        )
        self.assertEqual(
            list(watch.promo_matches(used, "channel", [(alert, watch.profile_for_alert(alert))])),
            [],
        )

    def test_30d_edge_cases_and_configurable_filters(self):
        # 1. Line 1 regular price + Line 2 deal price (conflicting_amounts recovery)
        rx = by_label(self.db, "RX 7600")
        p_dual = Message(
            "Crowman",
            10,
            None,
            "🔥 Placa De Vídeo Asrock Rx 7600 Challenger Pro Oc Amd Radeon R$ 1.989\n"
            "💵 R$ 1651\n"
            "🎟 Cupom: MODOTECH\n"
            "https://meli.la/1uNPNab",
            link="https://t.me/crowman/10",
        )
        (o_dual,) = watch.promo_matches(p_dual, "channel", [(rx, watch.profile_for_alert(rx))])
        self.assertEqual(o_dual.price, 165100)

        # 2. "DESCONTO NA FINALIZAÇÃO" after price is a checkout-discounted price, not discount amt
        p_fin = Message(
            "Talk PC",
            11,
            None,
            "🔥 Placa de Vídeo ASRock RX 7600 Challenger PRO OC AMD Radeon, 8GB\n"
            "💰 R$ 1647 DESCONTO NA FINALIZAÇÃO\n"
            "https://s.shopee.com.br/abc",
            link="https://t.me/talkpc/11",
        )
        (o_fin,) = watch.promo_matches(p_fin, "channel", [(rx, watch.profile_for_alert(rx))])
        self.assertEqual(o_fin.price, 164700)

        # 3. Joke headline mentioning old iPhone 6 + real iPhone 17e 256 GB deal
        p17e = by_label(self.db, "iPhone 17e 256")
        p_joke = Message(
            "Caça ofertas",
            12,
            None,
            "O IPHONE 6 DEPOIS DE TOMAR BOMBA\n"
            "📱 *Apple iPhone 17e 256 GB (branco e preto)*\n"
            "🔥 ~DE 5.729~ | *POR 3.699 no Pix*\n"
            "🎟 _Resgate o cupom: SMART10_\n"
            "🔗 https://link.amazon/abc",
            link="https://t.me/caca/12",
        )
        (o_joke,) = watch.promo_matches(p_joke, "channel", [(p17e, watch.profile_for_alert(p17e))])
        self.assertEqual((o_joke.store, o_joke.price), ("amazon", 369900))

        # 4. Configurable filters in Telegram menu: allow cashback + add excluded word
        p_cash = Message(
            "Canal",
            13,
            None,
            "iPhone 17e 256 GB Rosa com cashback\nR$ 3.600,00 no Pix\nhttps://meli.la/c1",
            link="https://t.me/canal/13",
        )
        # No built-in restriction: the post matches until the user blocks a word
        (o_cash,) = watch.promo_matches(p_cash, "channel", [(p17e, watch.profile_for_alert(p17e))])
        self.assertEqual(o_cash.price, 360000)

        # Add "cashback" to excluded words via menu
        promo_menu.handle_action(self.db, self.bot, f"flt_words:{p17e.id}:exclude", 11)
        promo_menu.handle(
            self.db,
            self.bot,
            {"message": {"chat": {"type": "private", "id": 123}, "text": "cashback, usado"}},
        )
        p17e_exc = next(a for a in promo_menu.alerts(self.db) if a.id == p17e.id)
        self.assertEqual(
            list(
                watch.promo_matches(
                    p_cash, "channel", [(p17e_exc, watch.profile_for_alert(p17e_exc))]
                )
            ),
            [],
        )

        # Reset filters back to defaults
        promo_menu.handle_action(self.db, self.bot, f"flt_reset:{p17e.id}", 12)
        p17e_rst = next(a for a in promo_menu.alerts(self.db) if a.id == p17e.id)
        self.assertEqual(p17e_rst.filter_config()["exclude"], [])
        self.assertTrue(p17e_rst.filter_config()["block_used"])

        # 5. Search variations typed by the user (no AI needed)
        promo_menu.handle_action(self.db, self.bot, f"flt_words:{p17e.id}:aliases", 13)
        promo_menu.handle(
            self.db,
            self.bot,
            {"message": {"chat": {"type": "private", "id": 123}, "text": "ip17e, iph 17e"}},
        )
        p17e_als = next(a for a in promo_menu.alerts(self.db) if a.id == p17e.id)
        self.assertEqual(p17e_als.filter_config()["aliases"], ["ip17e", "iph 17e"])
        self.assertIn("Variações de busca atualizadas", self.bot.messages[-1][0])
        p_alias = Message(
            "Canal",
            14,
            None,
            "IP17E 256GB preto\nR$ 3.500,00 no Pix\nhttps://meli.la/a1",
            link="https://t.me/canal/14",
        )
        (o_alias,) = watch.promo_matches(
            p_alias, "channel", [(p17e_als, watch.profile_for_alert(p17e_als))]
        )
        self.assertEqual(o_alias.price, 350000)

    def test_history_digest_groups_reposts_and_separates_ceiling(self):
        t1 = datetime(2026, 11, 27, 10, 26, tzinfo=timezone.utc)
        t2 = datetime(2026, 11, 27, 10, 29, tzinfo=timezone.utc)
        e1 = promo_history.HistoryEntry(
            offer=replace(
                self.offer,
                key='["17", "mercadolivre", ["MADRUXPTMANA"]]',
                title="iPhone 17 256 GB",
                store="mercadolivre",
                price=439900,
                coupons=["MADRUXPTMANA"],
                posts={"https://t.me/a/1": "Canal A"},
            ),
            seen_at=t1,
            within_ceiling=True,
            alert_ceiling=495000,
        )
        e2 = promo_history.HistoryEntry(
            offer=replace(e1.offer, posts={"https://t.me/b/2": "Canal B"}),
            seen_at=t2,
            within_ceiling=True,
            alert_ceiling=495000,
        )
        e_above = promo_history.HistoryEntry(
            offer=replace(
                e1.offer,
                key='["17", "amazon", []]',
                store="amazon",
                price=503000,
                coupons=[],
                posts={"https://t.me/c/3": "Canal C"},
            ),
            seen_at=t2,
            within_ceiling=False,
            alert_ceiling=495000,
        )
        e_above2 = promo_history.HistoryEntry(
            offer=replace(e_above.offer, price=503028, posts={"https://t.me/d/4": "Canal D"}),
            seen_at=t2,
            within_ceiling=False,
            alert_ceiling=495000,
        )
        chunks, above = promo_history.render_digest(
            "iPhone 17 256 GB",
            "últimas 24 horas",
            [e1, e2, e_above, e_above2],
            ceiling=495000,
        )
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(above), 1)
        body = chunks[0]
        self.assertIn("DENTRO DO TETO</b> · 1 oferta", body)
        self.assertIn("<blockquote>🏆 <b>R$ 4.399,00</b>", body)
        self.assertIn("Posts (2):", body)
        self.assertIn("Canal A", body)
        self.assertIn("Canal B", body)
        self.assertIn("FORA DO TETO</b> · 1 oferta (menor: <b>R$ 5.030,00</b>)", body)
        above_chunks, rem = promo_history.render_above_page(
            "iPhone 17 256 GB", "últimas 24 horas", above, offset=0, ceiling=495000
        )
        self.assertEqual(rem, 0)
        self.assertIn("OFERTAS FORA DO TETO", above_chunks[0])
        self.assertIn("R$ 5.030,00", above_chunks[0])

        # Menu flow: hist_new & home_new always send NEW messages (message_id=None)
        promo_menu.handle_action(self.db, self.bot, "hist_new", 20)
        self.assertIsNone(self.bot.messages[-1][1])
        self.assertIn("BUSCAR HISTÓRICO", self.bot.messages[-1][0])
        promo_menu.handle_action(self.db, self.bot, "home_new", 20)
        self.assertIsNone(self.bot.messages[-1][1])

        # Channel listing rendering
        ch_chunks = promo_history.render_channels(
            [
                promo_history.ChannelEntry("-1001", "Show de Ofertas", "showofertas2", "channel"),
                promo_history.ChannelEntry("-1002", "Canal Privado", "", "channel"),
            ]
        )
        self.assertIn("CANAIS MONITORADOS (2)", ch_chunks[0])
        self.assertIn("@showofertas2", ch_chunks[0])
        self.assertIn("(privado)", ch_chunks[0])

    def test_coupon_stopwords_ml_store_and_ai_alert_creation(self):
        from tgsearch import promo_ai

        # 1. "BLACK150 ou resgate no anúncio" must NOT extract RESGATE or APPLE as coupons
        p17e = by_label(self.db, "iPhone 17e 256")
        p_res = Message(
            "Canal",
            50,
            None,
            "Apple iPhone 17e 256GB\nR$ 3.600,00 no Pix com cupom: BLACK150 ou resgate no anúncio\n"
            "https://link.amazon/B0123",
            link="https://t.me/c/50",
        )
        (o_res,) = watch.promo_matches(p_res, "channel", [(p17e, watch.profile_for_alert(p17e))])
        self.assertEqual(o_res.coupons, ["BLACK150"])

        # 2. "Loja Oficial Magalu no ML" with /ml/ URL must map to Mercado Livre, not Magalu
        p_ml = Message(
            "Crowman",
            51,
            None,
            "Apple iPhone 17e 256GB\nR$ 3.600 no Pix\nUse o Cupom: CONECTAML + ELETRO300\n"
            "Loja Oficial Magalu no ML\nhttps://ofertas.ctlinks.com.br/ml/Yrnzcnw",
            link="https://t.me/c/51",
        )
        (o_ml,) = watch.promo_matches(p_ml, "channel", [(p17e, watch.profile_for_alert(p17e))])
        self.assertEqual(o_ml.store, "mercadolivre")

        # 3. AI-suggested alert creation: choice between AI filters and pure text
        from tgsearch import promo_tuning

        fake_sugg = promo_ai.TuneResult(
            promo_ai.Proposal(
                aliases=[],
                exclude=["water cooler", "kit upgrade", "pc gamer"],
                include=[],
                min_price=60000,
                suggested_ceiling=0,
                status="pode_melhorar",
                summary="Evita coolers baratos e PCs montados.",
                market_note="",
            ),
            {},
            promo_tuning.Evaluation(),
            promo_tuning.Evaluation(),
            1,
            0,
        )
        with (
            mock.patch.object(promo_ai, "enabled", return_value=True),
            mock.patch.object(promo_ai, "tune_alert", return_value=fake_sugg),
        ):
            promo_menu.handle_action(self.db, self.bot, "new", 60)
            promo_menu.handle(
                self.db,
                self.bot,
                {"message": {"chat": {"type": "private", "id": 123}, "text": "Ryzen 7 5800X3D"}},
            )
            promo_menu.handle(
                self.db,
                self.bot,
                {"message": {"chat": {"type": "private", "id": 123}, "text": "1800"}},
            )
            self.assertIn("Regra sugerida", self.bot.messages[-1][0])
            promo_menu.handle_action(self.db, self.bot, "confirm_ai", 61)
            created = next(a for a in promo_menu.alerts(self.db) if a.label == "Ryzen 7 5800X3D")
            cfg = created.filter_config()
            self.assertEqual(cfg["exclude"], ["water cooler", "kit upgrade", "pc gamer"])
            self.assertEqual(cfg["min_price"], 60000)

        # min_price blocks R$ 150 cooler even without matching an exclude word
        cheap_acc = Message(
            "Canal",
            52,
            None,
            "Suporte Ryzen 7 5800X3D\nR$ 150,00 no Pix\nhttps://meli.la/acc",
            link="https://t.me/c/52",
        )
        self.assertEqual(
            list(
                watch.promo_matches(
                    cheap_acc, "channel", [(created, watch.profile_for_alert(created))]
                )
            ),
            [],
        )

    def test_realtime_event_processing_and_job_queue(self):
        from types import SimpleNamespace

        from tgsearch import promo_jobs

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "live.sqlite3"
            with sqlite3.connect(db_path) as db:
                db.executescript(watch.SCHEMA)
                db.executescript(promo_delivery.SCHEMA)
                promo_jobs.init(db)
                promo_menu.init(db)
                add_user_alerts(db)

                # Simulate incoming real-time message in a monitored channel
                entity = SimpleNamespace(
                    id=555, broadcast=True, username="ofertas", title="Ofertas"
                )
                item = SimpleNamespace(
                    id=100,
                    message=(
                        "iPhone 17 256 GB Preto\nR$ 4.399,00 no Pix\n"
                        "Cupom MADRUXPTMANA\nhttps://meli.la/abc"
                    ),
                )
                count = watch._process_realtime_item(
                    db, self.bot, entity, "channel", "channel:555", item
                )
                self.assertEqual(count, 1)
                self.assertEqual(
                    db.execute("SELECT last_id FROM cursors WHERE chat = 'channel:555'").fetchone(),
                    (100,),
                )
                # Duplicate same item_id is ignored
                self.assertEqual(
                    watch._process_realtime_item(
                        db, self.bot, entity, "channel", "channel:555", item
                    ),
                    0,
                )

                # Heartbeat + job queue lifecycle
                self.assertFalse(promo_jobs.is_live_watcher_active(db))
                promo_jobs.touch_heartbeat(db)
                self.assertTrue(promo_jobs.is_live_watcher_active(db))
                db.execute(
                    "INSERT INTO promo_jobs (kind, payload, status, created_at) "
                    "VALUES ('channels', '{}', 'pending', 9999999999)"
                )
                db.commit()
                job_id, kind, payload = promo_jobs.claim_next(db)
                self.assertEqual((kind, payload), ("channels", {}))
                promo_jobs.complete(db, job_id, {"channels": []})
                self.assertIsNone(promo_jobs.claim_next(db))
                promo_jobs.clear_heartbeat(db)
                self.assertFalse(promo_jobs.is_live_watcher_active(db))

    def test_extract_item_name_skips_hype_and_shows_in_cards(self):
        ram_alert = promo_menu.Alert(
            99, "custom:memoria ddr5 16gb", "Memória DDR5 16GB", 200000, 0, '{"min_price": 40000}'
        )
        msg = Message(
            "Canal",
            1,
            None,
            "É PRA COMPRAAAAAAA AGORAAAAAAA!\n\n"
            "💎 Memória XPG Lancer Blade 16GB 6000MHz DDR5 RGB White | Terabyte\n\n"
            "💰 R$ 1.799,90 no Pix\n"
            "https://www.terabyteshop.com.br/produto/33578",
            link="https://t.me/canal/1",
        )
        (offer,) = watch.promo_matches(
            msg, "channel", [(ram_alert, watch.profile_for_alert(ram_alert))]
        )
        self.assertEqual(offer.item_name, "Memória XPG Lancer Blade 16GB 6000MHz DDR5 RGB White")
        live_html = promo_delivery.render(offer, None)
        self.assertIn("📦 Memória XPG Lancer Blade 16GB 6000MHz DDR5 RGB White", live_html)
        entry = promo_history.HistoryEntry(
            offer=offer,
            seen_at=datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc),
            within_ceiling=True,
            alert_ceiling=200000,
        )
        card = promo_history.format_offer_card(entry, best=True, show_title=False)
        self.assertIn("📦 Memória XPG Lancer Blade 16GB 6000MHz DDR5 RGB White", card)

    def test_ntfy_fires_only_on_new_alerts_not_on_edits(self):
        sent = []
        with mock.patch.object(
            promo_delivery, "notify_ntfy", side_effect=lambda o, prev: sent.append((o.price, prev))
        ):
            self.accept(0, 1)  # new alert -> ntfy fires
            self.accept(600, 2)  # edit within 1h -> ntfy must NOT fire
            self.accept(
                1200, 3, price=138900, payments=["R$ 1.389,00 no Pix"]
            )  # R$10 drop -> fires
        self.assertEqual(sent, [(139900, None), (138900, 139900)])
        payload = promo_delivery.build_ntfy_payload(
            self.offer, 149900, topic="test-topic", priority=5
        )
        self.assertEqual(payload["priority"], 5)
        self.assertIn("Caiu R$ 100,00", payload["title"])
        self.assertEqual(payload["click"], "https://example.com/produto")
        self.assertEqual(len(payload["actions"]), 2)

    def test_compact_6m_summary_aliases_and_review_apply(self):
        from tgsearch import promo_ai

        # 1. Compact summary for 30d/6m includes market stats
        t1 = datetime(2026, 9, 10, 14, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc)
        e1 = promo_history.HistoryEntry(
            offer=replace(self.offer, key='["a","amazon",[]]', store="amazon", price=100000),
            seen_at=t1,
            within_ceiling=True,
            alert_ceiling=150000,
        )
        e2 = promo_history.HistoryEntry(
            offer=replace(self.offer, key='["a","kabum",[]]', store="kabum", price=180000),
            seen_at=t2,
            within_ceiling=False,
            alert_ceiling=150000,
        )
        chunks, above = promo_history.render_digest(
            "Produto X",
            "últimos 6 meses",
            [e1, e2],
            ceiling=150000,
            compact_summary=True,
        )
        self.assertIn("RESUMO DE MERCADO", chunks[0])
        self.assertIn("Menor preço:</b> R$ 1.000,00", chunks[0])
        self.assertIn("Maior preço:</b> R$ 1.800,00", chunks[0])
        self.assertEqual(len(above), 1)

        # 2. Aliases allow matching hyphen/space variants on custom products
        drill = promo_menu.Alert(
            77,
            "custom:parafusadeira tb-21px",
            "Parafusadeira TB-21PX",
            12000,
            0,
            '{"aliases": ["tb 21px", "tb21px"], "exclude": ["bateria avulsa"]}',
        )
        post = Message(
            "Canal",
            77,
            None,
            "Furadeira The Black Tools TB21PX 21V\nPor R$ 99,90 no Pix\nhttps://s.shopee.com.br/1",
            link="https://t.me/c/77",
        )
        (offer,) = watch.promo_matches(post, "channel", [(drill, watch.profile_for_alert(drill))])
        self.assertEqual(offer.price, 9990)

        # 3. /revisar + review_run + review_apply updates filters & optional ceiling
        rx = promo_menu.alerts(self.db)[0]
        from tgsearch import promo_tuning

        fake_rev = promo_ai.TuneResult(
            promo_ai.Proposal(
                aliases=["rx7600"],
                exclude=["notebook", "pc gamer"],
                include=[],
                min_price=70000,
                suggested_ceiling=165000,
                status="pode_melhorar",
                summary="Adicione variações de busca e preço mínimo.",
                market_note="Teto dentro do mercado.",
            ),
            {},
            promo_tuning.Evaluation(),
            promo_tuning.Evaluation(),
            1,
            0,
        )
        with (
            mock.patch.object(promo_ai, "enabled", return_value=True),
            mock.patch.object(promo_ai, "tune_alert", return_value=fake_rev),
        ):
            promo_menu.handle_action(self.db, self.bot, f"review_run:{rx.id}", 90)
            self.assertIn("REVISÃO DO ALERTA (IA)", self.bot.messages[-1][0])
            promo_menu.handle_action(self.db, self.bot, f"review_apply:{rx.id}:all", 91)
        upd = next(a for a in promo_menu.alerts(self.db) if a.id == rx.id)
        self.assertEqual(upd.ceiling, 165000)
        self.assertEqual(upd.filter_config()["min_price"], 70000)
        self.assertEqual(upd.filter_config()["aliases"], ["rx7600"])


class RecordingBot(promo_delivery.Bot):
    """A real Bot whose HTTP call only records what would be sent."""

    def __init__(self, fail_with=None):
        super().__init__("1:x", 123)
        self.sent = []
        self.fail_with = fail_with

    def call(self, method, **payload):
        self.sent.append((method, payload))
        if method == "getUpdates":
            if len([m for m, _ in self.sent if m == "getUpdates"]) > 2:
                raise KeyboardInterrupt  # stop the endless loop after two polls
            return [
                {
                    "update_id": 7,
                    "message": {"chat": {"type": "private", "id": 123}, "text": "/menu"},
                }
            ]
        if method == "sendMessage" and self.fail_with:
            raise promo_delivery.BotError(self.fail_with)
        return {"message_id": 1}


def test_bot_message_never_sends_null_options():
    bot = RecordingBot()
    bot.message("oi", reply_markup=None, parse_mode="HTML")
    ((method, payload),) = bot.sent
    assert method == "sendMessage"
    assert "reply_markup" not in payload  # Telegram: "object expected as reply markup"
    assert payload["parse_mode"] == "HTML"


def test_long_channel_list_is_sent_without_null_markup(tmp_path):
    sources = tmp_path / "sources"
    sources.write_text("\n".join(f"@canal_de_ofertas_{i:03d}" for i in range(300)))
    bot = RecordingBot()
    with sqlite3.connect(":memory:") as db:
        db.executescript(promo_delivery.SCHEMA)
        promo_menu.init(db)
        promo_menu.handle_action(db, bot, "channels", None, sources_file=sources)
    messages = [p for m, p in bot.sent if m in ("sendMessage", "editMessageText")]
    assert len(messages) > 2  # loading message plus a list split in several chunks
    assert all(p.get("reply_markup", {}) is not None for p in messages)
    assert "reply_markup" in messages[-1]  # navigation stays on the last chunk


def test_permanent_bad_request_is_skipped_not_retried_forever(tmp_path, capsys):
    bot = RecordingBot(fail_with="Bad Request: object expected as reply markup")
    with pytest.raises(KeyboardInterrupt):
        promo_menu.run(tmp_path / "state.sqlite3", bot)
    offsets = [p["offset"] for m, p in bot.sent if m == "getUpdates"]
    assert offsets == [0, 8, 8]  # the rejected update is acknowledged once
    assert "skipped update: Bad Request" in capsys.readouterr().err


if __name__ == "__main__":
    unittest.main()
