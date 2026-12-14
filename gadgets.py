import re
from urllib.parse import quote_plus
from core import run_agent, parallel_map, now_iso

NS = "not stated"

# Search-page templates for the four retailers named in the brief. No prices are stored anywhere.
RETAILERS = {
    "Amazon": "https://www.amazon.in/s?k={q}",
    "Flipkart": "https://www.flipkart.com/search?q={q}",
    "Croma": "https://www.croma.com/searchB?q={q}%3Arelevance&text={q}",
    "Reliance Digital": "https://www.reliancedigital.in/search?q={q}",
}
BAD_WORDS = ("case", "cover", "protector", "charger", "renewed", "refurbished", "used", "skin",
             "tempered", "adapter", "cable", "stand", "bag", "sleeve")


# ---------- 1. Query understanding ----------
def parse_query(q):
    q = " ".join(q.strip().split())
    sizes = [f"{n}{u}" for n, u in re.findall(r"(\d+)\s?(gb|tb)", q.lower())]
    spec = {"query": q, "sizes": sizes}
    if len(q.split()) < 2 or not re.search(r"\d", q):
        spec["clarify"] = ("The query is too vague to match one product. Add the model number and, "
                           "where known, RAM, storage and colour (for example: iPhone 15 128GB black).")
    return spec


def parse_cards(text):
    cards = []
    for part in text.split(","):
        w = part.lower().split()
        if not w:
            continue
        ctype = next((x for x in w if x in ("credit", "debit")), "")
        bank = " ".join(x for x in w if x not in ("credit", "debit", "card"))
        if bank:
            cards.append((bank, ctype))
    return cards


# ---------- 2. Price helpers ----------
def to_inr(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^\d.]", "", str(v).replace(",", ""))   # handles the rupee sign and 1,29,900
    try:
        return float(s) if s else None
    except ValueError:
        return None


def _norm(t):
    return re.sub(r"(\d+)\s+(gb|tb)", r"\1\2", t.lower())


def match_confidence(spec, title):
    if not title or title == NS or title == "not found":
        return 0.0
    t = _norm(title)
    if any(re.search(rf"\b{w}\b", t) for w in BAD_WORDS):
        return 0.1
    toks = [w for w in re.findall(r"[a-z0-9]+", _norm(spec["query"])) if w not in ("ram", "ssd", "with")]
    conf = sum(w in t for w in toks) / max(len(toks), 1)
    if not spec["sizes"]:
        conf = min(conf, 0.6)       # storage not given, so the variant cannot be confirmed
    return round(conf, 2)


# ---------- 3. Offers and effective price ----------
def card_ok(offer, cards):
    blob = f"{offer.get('provider', '')} {offer.get('instrument', '')}".lower()
    if not re.search(r"card|bank|credit|debit", blob):
        return True                  # not tied to a card
    for bank, ctype in cards:
        if bank in blob and (not ctype or ctype in blob or not re.search(r"credit|debit", blob)):
            return True
    return False


def effective_price(price, offers, cards):
    """Subtract only the largest eligible instant discount, within its cap and minimum order."""
    best, used = 0.0, None
    for o in offers if isinstance(offers, list) else []:
        if not isinstance(o, dict) or str(o.get("benefit_type", "")).lower() != "instant":
            continue
        if not card_ok(o, cards):
            continue
        if price < (to_inr(o.get("min_order")) or 0):
            continue
        d = to_inr(o.get("amount")) or 0
        pct = to_inr(o.get("percentage"))
        if pct:
            d = max(d, price * pct / 100)
        cap = to_inr(o.get("cap"))
        if cap:
            d = min(d, cap)
        if d > best:
            best, used = d, o
    note = "" if cards else " No cards were declared, so card-linked offers were not applied."
    if used:
        basis = (f"Listed price minus the largest eligible instant offer ({used.get('provider')}, "
                 f"{used.get('instrument')}), within its cap and minimum order. "
                 f"Cashback, EMI and exchange offers are not subtracted.{note}")
    else:
        basis = f"No eligible instant offer, so the effective price equals the listed price.{note}"
    return round(price - best), basis


# ---------- 4. Reading one retailer ----------
def make_goal(spec, pincode):
    pin = f"If the page has a delivery pincode box, enter {pincode} to read delivery and stock. " if pincode else ""
    return (
        f"This is a shopping search page. Find the one listing that exactly matches: '{spec['query']}'. "
        "Skip sponsored results, accessories, cases, renewed or refurbished units and other storage or colour variants. "
        f"Open that product page. {pin}Do NOT log in, add to cart or buy anything. "
        "Expand the bank offers section (any offers panel or modal) and read every offer. "
        "Return JSON with keys: listed_title, matched_variant, listed_price (number in INR), mrp (number in INR), "
        "seller, availability (in stock, out of stock or pre-order), delivery_estimate, product_url, "
        "offers (a list of objects with: provider, instrument (credit card, debit card, UPI or other), "
        "benefit_type (instant, cashback, emi or exchange), amount (INR), percentage, cap (INR), "
        "min_order (INR), validity, terms_url). "
        "If no listing matches return {'listed_title': 'not found'}. If a value is not shown write 'not stated'. Never guess."
    )


def read_retailer(name, spec, cards, pincode, budget):
    url = RETAILERS[name].format(q=quote_plus(spec["query"]))
    row = {"retailer": name, "listed_title": NS, "matched_variant": NS, "listed_price": None, "mrp": None,
           "discount_pct": None, "seller": NS, "availability": NS, "delivery_estimate": NS, "offers": [],
           "effective_price": None, "basis": NS, "match_confidence": 0.0, "product_url": url,
           "retrieved_at": now_iso(), "status": "failed", "reason": "", "within_budget": NS}
    out = run_agent(url, make_goal(spec, pincode), stealth=True, timeout=360)
    row["retrieved_at"] = out.get("retrieved_at", now_iso())
    if not out.get("ok"):
        err = str(out.get("error", "failed"))
        blocked = re.search(r"captcha|block|denied|403|robot|forbidden|challenge", err.lower())
        row["status"], row["reason"] = ("blocked" if blocked else "failed"), err
        return row
    data = out["result"] if isinstance(out["result"], dict) else {}
    title = str(data.get("listed_title", NS))
    if title.lower() == "not found" or title == NS:
        row["reason"] = "No exactly matching listing was found."
        return row
    price, mrp = to_inr(data.get("listed_price")), to_inr(data.get("mrp"))
    row.update({"listed_title": title, "matched_variant": str(data.get("matched_variant", NS)),
                "seller": str(data.get("seller", NS)), "availability": str(data.get("availability", NS)),
                "delivery_estimate": str(data.get("delivery_estimate", NS)),
                "product_url": str(data.get("product_url") or url), "listed_price": price, "mrp": mrp,
                "offers": data.get("offers") if isinstance(data.get("offers"), list) else []})
    row["match_confidence"] = match_confidence(spec, title)
    if price and mrp and mrp >= price:
        row["discount_pct"] = round(100 * (mrp - price) / mrp, 1)
    if "out of stock" in row["availability"].lower():
        row["status"], row["reason"] = "out of stock", "The listing says out of stock."
    elif not price:
        row["status"], row["reason"] = "failed", "No price could be read from the page."
    else:
        row["status"] = "ok"
        row["effective_price"], row["basis"] = effective_price(price, row["offers"], cards)
        if row["match_confidence"] < 0.6:
            row["reason"] = "Low match confidence: check that this is the requested variant."
        if budget:
            row["within_budget"] = "yes" if row["effective_price"] <= budget else "no"
    return row


# ---------- 5. Pipeline and recommendation ----------
def run_gadgets(query, pincode="", cards_text="", budget=0, progress=print):
    spec = parse_query(query)
    if spec.get("clarify"):
        return {"clarify": spec["clarify"]}
    cards = parse_cards(cards_text)
    progress("Reading 4 retailers at once (each can take a few minutes)...")
    rows = parallel_map(lambda n: read_retailer(n, spec, cards, pincode, budget), list(RETAILERS), max_workers=4)
    rows = [r for r in rows if "retailer" in r]
    good = [r for r in rows if r["status"] == "ok" and r["match_confidence"] >= 0.6]
    rec = []
    if good:
        eff = min(good, key=lambda r: r["effective_price"])
        lst = min(good, key=lambda r: r["listed_price"])
        rec.append(f"Lowest effective price: {eff['retailer']} at INR {eff['effective_price']:,.0f}.")
        rec.append(f"Lowest listed price: {lst['retailer']} at INR {lst['listed_price']:,.0f}.")
        for r in (eff, lst):
            s = r["seller"].lower()
            if r["seller"] != NS and r["retailer"].split()[0].lower() not in s:
                rec.append(f"Trade-off: {r['retailer']} sells through {r['seller']}, which may be a third-party seller.")
    else:
        rec.append("No retailer returned a confident match with a price, so there is no recommendation.")
    return {"rows": rows, "recommendation": rec, "spec": spec, "retrieved_at": now_iso()}


# ---------- Streamlit tab ----------
def render():
    import streamlit as st
    import pandas as pd
    from core import to_csv, to_json

    with st.form("gadget_form"):
        q = st.text_input("Product (brand, model, RAM, storage, colour)", "iPhone 15 128GB")
        pin = st.text_input("Delivery pincode (optional)", "")
        cards = st.text_input("Cards held: bank and type only, for example HDFC credit, SBI debit (optional)", "")
        st.caption("Never type card numbers.")
        budget = st.number_input("Budget in INR (0 means none)", 0, 1000000, 0)
        go = st.form_submit_button("Compare prices")
    if go:
        with st.status("Reading retailers...", expanded=True) as status:
            st.session_state["gadget_out"] = run_gadgets(q, pin.strip(), cards, int(budget), progress=st.write)
            status.update(label="Done", state="complete")
    out = st.session_state.get("gadget_out")
    if not out:
        return
    if out.get("clarify"):
        st.warning(out["clarify"])
        return
    st.caption(f"Retrieved {out['retrieved_at']}. Prices change through the day and may differ by pincode. "
               "Confirm on the retailer's page before buying.")
    for line in out["recommendation"]:
        st.write(line)
    rows = out["rows"]
    for r in rows:
        if r["status"] in ("blocked", "failed"):
            st.error(f"{r['retailer']} {r['status']}: {r['reason']}")
    cols = ["retailer", "status", "listed_title", "match_confidence", "listed_price", "mrp", "discount_pct",
            "effective_price", "seller", "availability", "delivery_estimate", "within_budget", "basis",
            "retrieved_at", "product_url", "reason"]
    st.dataframe(pd.DataFrame(rows)[cols].astype(str), width="stretch")
    with st.expander("Offers found (full conditions)"):
        for r in rows:
            st.write(f"**{r['retailer']}**", r["offers"] or "none read")
    a, b = st.columns(2)
    a.download_button("CSV", to_csv(rows), "prices.csv")
    b.download_button("JSON", to_json(rows), "prices.json")