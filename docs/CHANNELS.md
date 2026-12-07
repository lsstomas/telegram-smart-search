# Deal channels

The Telegram channels and groups that the reference PromoBot instance watches. Use this list
to bootstrap your own `sources` file.

**You must be a member.** `watch-live` reads through *your* Telegram account, so join each chat
with that account first. A numeric ID works only after you have joined.

- **Public** chats: open the `t.me` link and tap *Join*. In `sources` you can use either
  `@username` or the numeric ID.
- **Private** chats (no username): you need an invite link from a member or admin. After you
  join, use the numeric ID.

Activity is the text-post rate measured on 2026-12-07 over each chat's
last 60 posts. Busy groups (hundreds of posts a day) are fine: the bot only alerts on matches.

## Hardware, tech and gaming

| Name | Join | ID (for `sources`) | Type | Activity |
|---|---|---|---|---|
| ⚡️Ofertas de Hardware do Santana | [@Santanatechofertas](https://t.me/Santanatechofertas) | `-1002921180566` | channel | ~628/day |
| Bench Promos - Cupons e Promoções | [@BenchPromos](https://t.me/BenchPromos) | `-1001686905299` | channel | ~12/day |
| Promos_Tech - Cupons e ofertas | [@Promos_tech1](https://t.me/Promos_tech1) | `-1001358511645` | channel | ~232/day |
| Talk PC Ofertas | [@TalkPC](https://t.me/TalkPC) | `-1002063152651` | channel | ~609/day |
| Ofertas Adrenaline | [@ofertasadrenaline](https://t.me/ofertasadrenaline) | `-1001501035980` | channel | ~62/day |
| Dandantech Descontos | [@dandantechdesconto](https://t.me/dandantechdesconto) | `-1002381659083` | channel | ~198/day |
| KaBuM! | [@ofertaskabum](https://t.me/ofertaskabum) | `-1001612873332` | channel | ~10/day |
| PROMOÇÕES DeFault Gaming Gear | [@defaultgamingbr](https://t.me/defaultgamingbr) | `-1002248154710` | channel | ~2/day |
| Tech GAMER PROMOÇÕES--🏷 | [@familiaconexaorj](https://t.me/familiaconexaorj) | `-1001516508542` | group | ~974/day |
| 🎮MEGA OFERTAS GAMER--🏷🎮 | private: invite only | `-1001824945851` | group | ~974/day |
| 🤝Chat - Crowman Tech Promoções | [@crowmantechchat](https://t.me/crowmantechchat) | `-1001807667187` | group | ~1383/day |
| Bench Promos - Chat | [@BenchPromosChat](https://t.me/BenchPromosChat) | `-1001643083833` | group | ~153/day |
| Fraguas84 Promoções | [@Fraguas84Oficial](https://t.me/Fraguas84Oficial) | `-1001871700299` | channel | ~230/day |
| LinksBR - Promoções | [@LinksBrazil](https://t.me/LinksBrazil) | `-1001260857435` | channel | ~20/day |

## General deals and coupons

| Name | Join | ID (for `sources`) | Type | Activity |
|---|---|---|---|---|
| Achadinhos do dia 👻 | [@Achadinhosdodja](https://t.me/Achadinhosdodja) | `-1003825677668` | group | ~236/day |
| Caça ofertas👨‍💻 | [@PromosDiariamente1](https://t.me/PromosDiariamente1) | `-1003646858151` | group | ~754/day |
| Achados com Valeria Lima | private: invite only | `-1004437980009` | group | ~492/day |
| JN OFERTAS & CUPONS | private: invite only | `-1003511243236` | group | ~1368/day |
| JN ACHOU PRA VOCÊ | private: invite only | `-1003343881425` | group | ~1368/day |
| 🛍️ Garimpo de Ofertas | private: invite only | `-1003780242697` | group | ~120/day |
| Garantido Ofertas 🎁 | [@melhoresofertasgarantidass](https://t.me/melhoresofertasgarantidass) | `-1003433240749` | group | ~974/day |
| 𝗖𝗨𝗣𝗢𝗡𝗦 𝗦𝗵𝗼𝗽𝗲𝗲 /Mercado Livre 𝗔𝗹𝗶𝗲𝘅𝗽𝗿𝗲𝘀𝘀 🔖🏷 | private: invite only | `-1004406626919` | group | ~9/day |
| Show de Ofertas 2.0 | [@showofertas2](https://t.me/showofertas2) | `-1001933276285` | group | ~611/day |
| OFERTAS 24H | [@ofertasodiatodo](https://t.me/ofertasodiatodo) | `-1004480831957` | group | ~999/day |
| IURI INDICA | [@iuriindica](https://t.me/iuriindica) | `-1001352231186` | channel | ~172/day |
| [#2] GRANDES ACHADINHOS DA MI [#2]🛒 | [@GrandesachadosdaMi](https://t.me/GrandesachadosdaMi) | `-1003056692344` | group | ~763/day |
| “𝙋𝙧𝙤𝙢𝙤𝙘̧𝙤̃𝙚𝙨 𝙙𝙤 𝘿𝙞𝙖 💸 – (GRUPO ACHADINHOS) | [@promodolar1](https://t.me/promodolar1) | `-1001973237853` | group | ~62/day |
| 🔥EscolhaSegura // Grupo de Ofertas🔥 | [@escolhasegura](https://t.me/escolhasegura) | `-1001176023440` | channel | ~28/day |
| HOMEM CHEIROSO // OFERTAS 💰 | [@HomemCheiroso](https://t.me/HomemCheiroso) | `-1002336565652` | channel | ~10/day |
| PromoLab #4 | [@opromolab4](https://t.me/opromolab4) | `-1004396181233` | group | ~1278/day |

## Candidates (not watched yet)

Deal chats the reference account follows but does not watch yet:

| Name | Join | ID (for `sources`) | Type | Activity |
|---|---|---|---|---|
| Promoções Mind the Headphone | private: invite only | `-1001983789888` | group | ~2/day |

- **Promoções Mind the Headphone**: low volume, niche (headphones and audio).

## Ready-to-copy `sources`

One chat per line. A line that starts with `#` is a comment; comments at the end of a line
are **not** supported. Usernames are used where they exist, so the file
works for anyone who has joined the chats. Private chats use the numeric ID.

```text
# ⚡️Ofertas de Hardware do Santana
@Santanatechofertas
# Bench Promos - Cupons e Promoções
@BenchPromos
# Promos_Tech - Cupons e ofertas
@Promos_tech1
# Talk PC Ofertas
@TalkPC
# Ofertas Adrenaline
@ofertasadrenaline
# Dandantech Descontos
@dandantechdesconto
# KaBuM!
@ofertaskabum
# PROMOÇÕES DeFault Gaming Gear
@defaultgamingbr
# Tech GAMER PROMOÇÕES--🏷
@familiaconexaorj
# 🎮MEGA OFERTAS GAMER--🏷🎮
-1001824945851
# 🤝Chat - Crowman Tech Promoções
@crowmantechchat
# Bench Promos - Chat
@BenchPromosChat
# Fraguas84 Promoções
@Fraguas84Oficial
# LinksBR - Promoções
@LinksBrazil
# Achadinhos do dia 👻
@Achadinhosdodja
# Caça ofertas👨‍💻
@PromosDiariamente1
# Achados com Valeria Lima
-1004437980009
# JN OFERTAS & CUPONS
-1003511243236
# JN ACHOU PRA VOCÊ
-1003343881425
# 🛍️ Garimpo de Ofertas
-1003780242697
# Garantido Ofertas 🎁
@melhoresofertasgarantidass
# 𝗖𝗨𝗣𝗢𝗡𝗦 𝗦𝗵𝗼𝗽𝗲𝗲 /Mercado Livre 𝗔𝗹𝗶𝗲𝘅𝗽𝗿𝗲𝘀𝘀 🔖🏷
-1004406626919
# Show de Ofertas 2.0
@showofertas2
# OFERTAS 24H
@ofertasodiatodo
# IURI INDICA
@iuriindica
# [#2] GRANDES ACHADINHOS DA MI [#2]🛒
@GrandesachadosdaMi
# “𝙋𝙧𝙤𝙢𝙤𝙘̧𝙤̃𝙚𝙨 𝙙𝙤 𝘿𝙞𝙖 💸 – (GRUPO ACHADINHOS)
@promodolar1
# 🔥EscolhaSegura // Grupo de Ofertas🔥
@escolhasegura
# HOMEM CHEIROSO // OFERTAS 💰
@HomemCheiroso
# PromoLab #4
@opromolab4
```

Keep this list in sync when you add or remove a channel in production. Never add personal
or invite-only links that their owners did not mean to share publicly.
