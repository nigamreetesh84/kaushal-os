# Kaushal OS — prototype

Kaushal OS turns a business's past WhatsApp and email conversations into **governed AI skills**:
versioned YAML packages with evidence, a trust rung, tool limits and escalation rules. Skills
earn autonomy step by step (shadow → draft → approve-to-send → auto within limits) and learn
from the owner's edits only through replay-tested, versioned diffs.

This is a working, end-to-end prototype of the blueprint. It runs fully offline on synthetic
data. **All measured numbers below come from synthetic chats and a simulated owner.**

## Quick start

```bash
pip install -r requirements.txt
python -m pytest -q                     # 41 tests, about 1.5 minutes
python -m kaushal_os demo               # full pipeline, writes results/ (~1.5 minutes)
python -m kaushal_os serve              # both views at http://127.0.0.1:8000
```

## Two views on one backend

`python -m kaushal_os serve` serves three pages from the same API and database:

| Page | For | Open |
|---|---|---|
| Owner phone view | A shop owner checking between customers | http://127.0.0.1:8000/owner |
| Enterprise console | NBFCs and multi-branch businesses | http://127.0.0.1:8000/console |
| Classic dashboard | The original one-page dashboard | http://127.0.0.1:8000/classic |

**Owner phone view** (`web/owner.html`, plain HTML/JS, mobile first, English or Hinglish).
Tap **Load a demo shop** (1,500 synthetic chats, about 15 s), approve the new skills on the
Skills tab, then **More → Add 10 sample customer messages**. The first screen is the reply
queue: upset customers first, then one-tap **Send** or **Edit** (with "always answer like this"),
practice answers while a skill is in Shadow, and banners for new skills and for a skill that has
earned auto-send and is waiting for the owner's OK. Each skill shows its trust level in plain
words, a four-step ladder and its progress to the next level. **Learning** shows changes Kaushal
learned, blocked price changes to confirm, and the weekly check of auto-sent replies.

**Enterprise console** (`web/console.html`). On an empty database, press **Create the demo
organisation**, or build it ahead of time:

```bash
python -m kaushal_os console-demo --db kaushal.db   # Sahyog Finance: 2 branches, 5 users (about 40 s)
python -m kaushal_os serve --db kaushal.db
```

Then sign in as any of the five demo users. Sidebar: Dashboard, Approvals, Review queue,
Skills, Regression, Audit log, Users & roles, Approval policy, with a branch switcher.

- **Roles** owner, reviewer, compliance, admin. The API checks the role on every call for a
  tenant that has users (401 without a session, 403 for the wrong role or branch); the console
  only greys out buttons to match. The permission matrix is on the Users & roles page and in
  `kaushal_os/governance.py`. Every denial is written to the audit log with who tried.
- **Approval chains.** In an organisation, each move up the trust ladder opens a promotion
  request when the engine's evidence gates are met. Default chains: Draft needs a reviewer;
  Approve-to-send needs reviewer then compliance; Auto within limits needs reviewer, compliance,
  then owner. Steps go in order, need the exact role, and one person cannot approve two steps.
  Moves down (complaints, failed weekly audits, a compliance decision) apply at once and close
  any open request. A rejected request is not raised again until 50 more decisions come in.
  A single shop (no users) keeps the old behaviour except that auto-send waits for the owner's tap.
- **Audit log** with filters (event, skill, action, person, date range), paging and **CSV
  export**. Every row carries the person who acted; the export is itself logged, and cells that
  start like a spreadsheet formula are prefixed so they open as text.
- **Regression report** per skill: the current version replayed on frozen past chats, compared
  with the previous version, every learned change with its replay before and after, and the
  skill's promotion history. **Run full replay** scores the whole branch.
- **Company sign-in is a stub.** `/api/auth/sso/stub-login` issues a 12-hour local session for a
  seeded user by email; no SAML or OIDC provider is called. Set `KAUSHAL_DEV_SSO=0` to switch the
  stub off (the console then cannot sign in at all).

The demo organisation is synthetic: a third vertical, Sahyog Finance (EMI dates, statements,
foreclosure, NOC, KYC updates, branch timings; payments and foreclosure are mined as sensitive),
with simulated people marked `"simulated": true` in the audit log.

In the classic dashboard, open **Import → Try with synthetic data**, then **Skills** to approve
proposals, **Try a message** to route a customer message, **Inbox** to send or edit drafts,
**Learning** to see replay-gated diffs and **Audit** for the per-reply log.

Other commands:

```bash
python -m kaushal_os synth --vertical d2c -n 1000 --out data          # also: coaching, nbfc
python -m kaushal_os mine data/d2c_whatsapp_export.txt --business "Chai Patti Co."
python -m kaushal_os validate examples/marketplace_courier_delay.yaml
python -m kaushal_os schema > schema/kaushal_skill.schema.json
```

`mine` also works on a real WhatsApp "Export chat" text file (Android or iOS format); pass your
business name exactly as it appears in the export.

## What was measured (run of `python -m kaushal_os demo`, seed 7)

Full numbers: `results/REPORT.md` and `results/metrics.json`.

| What | Result |
|---|---|
| Mining, D2C tea brand, 2,105 past chats | 14 proposals in ~4 s; 95.7% of known question types covered; purity 0.93 |
| Question types found | 11 of 12; refund status merged with failed payments (their replies state the same "5-7 working days") |
| Replay on 200 frozen past chats (never mined) | 87% answered, 99.4% of answers match the owner's real reply on facts and wording |
| Live simulation, 3,000 messages | 91.8% routing accuracy; 97% of known-type messages routed; 72% of one-off questions left to the owner |
| Escalation | 128 of 128 angry messages escalated; 0 calm messages flagged angry |
| Large-model share | 9.6% of messages; 15.5% get a large call or go to the owner |
| Estimated model cost | **Rs 0.159 per chat** (target under Rs 0.20), from list-price assumptions |
| Trust ladder | order_status reached rung 3 after ~1,800 messages and passed its audit sample; 7 skills reached rung 2; sensitive skills stayed at 2 or below |
| Learning | A Rs 499 → 599 free-shipping change: 3 owner edits → diff → replay dropped 1.0 → 0.0 → **blocked** until the owner confirmed it as a policy change |
| New skills from unknowns | Diwali gift-wrap questions (new in live traffic) became a skill; refund status, which mining had folded into failed payments, came back as its own skill |
| Privacy | 0 of 5,400 real phone numbers and 0 of 330 name combinations found anywhere in the database |
| Second vertical (coaching institute) | 9 proposals, purity 0.99; replay accuracy 1.0 on 138 answered chats |

**How to read these numbers.** The chats come from templates, so owners answer far more
consistently than real people do, and the simulated owner uses the synthetic ground truth to
approve, merge and judge. Real data will score lower. Model costs are estimates (see
`kaushal_os/config.py: CostModel`), not bills. The "large model" in these runs is an offline
nearest-neighbour stand-in; it is charged at frontier-model price but does not behave like one.

## How it maps to the blueprint

| Blueprint layer | In this prototype | File |
|---|---|---|
| Connect channels | WhatsApp export parser and JSONL import (real); WhatsApp Cloud API and Gmail are stubs that raise `NotConfigured` | `channels.py` |
| Mask PII before storage | Phones, emails, UPI IDs, Aadhaar, PAN, cards, pincodes, names (profile, "my name is", sign-offs); vault kept in memory only | `pii.py` |
| Skill Miner | TF-IDF (word + character n-grams) → HDBSCAN on question **and** answer → merge clusters whose answers state the same facts (this joins Hindi, Hinglish and English) → YAML with evidence, coverage, router hold-out accuracy, answer consistency | `miner.py` |
| Owner approval | Approve, reject, rename, merge proposals, edit YAML (validated), roll back | `engine.py`, `api.py`, `web/owner.html` |
| Roles and approval chains | Roles enforced in the API, promotion requests with ordered multi-person approval, stubbed company sign-in, actor on every audit row | `governance.py`, `web/console.html` |
| Cheap router | Logistic regression + nearest-neighbour novelty check; large-model fallback only below the skill's confidence | `router.py` |
| Skill executor | Retrieves the closest past answer whose slots can be filled ({order_id}, {order_status}, {customer_name}), calls allowed tools, enforces allowed / needs_approval / forbidden | `executor.py`, `slots.py` |
| Trust ladder | Gates from the blueprint (50 @ 85%, 100 @ 90%, 200 @ 95% unchanged + 0 complaints, weekly audit sample at rung 3); complaints demote one rung; sensitive skills capped at rung 2; rung 3 sends only in set hours | `engine.py`, `config.py` |
| Governance | No rule from one correction (3 similar or "make this a rule"); every diff replayed against frozen past chats and shipped only if accuracy does not drop; versioned; one-call rollback; misrouted answers go to the unknown pool instead of teaching the wrong skill | `engine.py` |
| Unknowns | Unmatched messages get a suggested reply; owner replies are re-mined into new skill proposals | `engine.py` |
| Marketplace | Imported skills are forced to rung 0 and "proposed" | `engine.py` |
| Audit log | Every reply: skill, version, rung, confidence, model path, action, estimated cost, evidence chat IDs | `store.py` |
| Registry | SQLite behind a `Store` class (same methods map to Postgres + pgvector) | `store.py` |
| Open skill format | Pydantic model, JSON Schema, governance validator | `skill_spec.py`, `schema/` |

## The Kaushal Skill format (v0.1)

See `schema/kaushal_skill.schema.json` and any file in `results/skills/`. The validator adds
governance rules on top of the schema:

- `issue_refund`, `change_price`, `promise_delivery_date`, `make_payment`, `cancel_order` and
  `apply_discount` can never be in `tools.allowed`.
- A tool may appear in only one of allowed / needs_approval / forbidden.
- `category: sensitive` (refund, payment, legal, medical) cannot pass rung 2.
- Marketplace skills must arrive at rung 0.
- Unknown fields are rejected.

Offline, drafts come from the skill's evidence (past answers with slots), so `instructions` are
documentation for the owner and input for an LLM drafter. With `KAUSHAL_LLM=claude` the router's
fallback uses Claude through the official SDK (`pip install anthropic`, then `ant auth login` or
set `ANTHROPIC_API_KEY`); that path is written but was **not** run for these results.

## Gaps before real use

1. **Real data.** Nothing here has seen a real shop's chats. Expect lower purity, more one-off
   questions and much less consistent owner replies. At 800 synthetic chats purity already fell
   to 0.73, so plan on roughly 2,000+ conversations per shop for useful mining.
2. **Cross-language meaning.** TF-IDF has no shared meaning across Devanagari and Latin script;
   clusters join only when the answers share facts. Fact-less answers ("please share your order
   ID") stayed split by language and had to be merged by the owner. A multilingual embedding
   model (`SentenceTransformerEmbedder` is stubbed) is the first upgrade.
3. **Large-model fallback.** The offline stand-in resolves few of the hard cases correctly
   (about a third on the validation sample). A real model must be measured before trusting the
   cost and accuracy figures for that 10%.
4. **Drafting is retrieval, not generation.** It can only say what the owner has said before.
   Good for safety, weak for new combinations; an LLM drafter needs its own replay tests.
5. **Owner simulation.** Approvals, merges, edits, complaints and audits come from a simulated
   owner using ground truth. Real owners will be slower, noisier and sometimes wrong.
6. **Refund vs failed payment** were mined as one skill because their replies state the same
   facts. Safe (it is marked sensitive). In the live run refund questions came back as their own
   skill only through the unknown pool; there is no tool for the owner to split a skill yet.
7. **Contaminated clusters** can carry another skill's answers (the COD skill held some shipping
   replies and so picked up the 499 → 599 change too; replay showed no harm). Better cluster
   cleaning and an owner view of outliers are needed.
8. **Sensitivity is sticky.** Merging a sensitive proposal into a skill makes the whole skill
   sensitive (capped at rung 2). In the run, mixed unknown clusters made `discount_code` and
   `gift_wrap` sensitive. Safe, but the owner needs a way to review and clear that flag.
9. **Policy changes.** Replay correctly blocks a price change; the owner override marks stale
   frozen chats. There is no scheduled refresh of the frozen set yet.
10. **Channels.** No WhatsApp Business Cloud API, Gmail OAuth, webhooks, 24-hour session rules or
   template messages. Bulk history depends on chat exports.
11. **Security and compliance.** Organisations get roles and sessions, but company sign-in is a
    stub, a single shop has no sign-in at all, and there is no tenancy isolation at the database
    level, encryption at rest, consent screens, retention policy or DPDP Act review. Masking is regex-based and will miss some PII
    (addresses, unusual name formats, other Indian languages).
12. **Scale.** SQLite, single process, the router retrains in-process on every skill change. Redis
    jobs, Postgres + pgvector and per-tenant model caching are not built.
13. **Prices and thresholds** (trust gates, Rs 0.02 / 0.90 per call, Rs 1 per chat) are hypotheses.
14. **The two views were checked through their API calls and a JavaScript syntax check, not in a
    browser.** No phone or desktop browser was available in the build workspace, so layout, tap
    targets and the Hinglish wording still need a look on a real phone and screen.

## Layout

```
kaushal_os/   pii, text, slots, skill_spec, channels, embeddings, llm, miner, router,
              executor, store, engine, governance, api, demo, console_demo, synth, cli
kaushal_os/web/  home.html, owner.html (phone), console.html (enterprise), index.html (classic)
tests/        41 tests (PII, spec, parser, miner, engine governance, API, roles, approval chains, audit export, both views)
examples/     a marketplace skill
schema/       Kaushal Skill JSON Schema
results/      REPORT.md, metrics.json, mined skills, a sample WhatsApp export (all synthetic)
```
