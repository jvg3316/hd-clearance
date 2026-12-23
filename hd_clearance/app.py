"""HD Clearance - buscador de rebajas por tienda: Home Depot, Lowe's y Walmart (via SerpApi).

Corre como app de Home Assistant (ingress). Solo usa la libreria estandar de Python.

Vistas:
  ?view=search  -> busqueda manual por palabras
  ?view=deals   -> "Mejores ofertas": resultado de los barridos por tienda
"""
import hashlib
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OPTIONS_FILE = os.environ.get("HDC_OPTIONS", "/data/options.json")
CACHE_FILE = os.environ.get("HDC_CACHE", "/data/cache.json")
SWEEP_FILE = os.environ.get("HDC_SWEEP", "/data/sweep.json")
AMZ_FILE = os.environ.get("HDC_AMZ", "/data/amazon.json")
SP_ENDPOINT = os.environ.get("HDC_SP_ENDPOINT", "https://sellingpartnerapi-na.amazon.com")
LWA_URL = os.environ.get("HDC_LWA_URL", "https://api.amazon.com/auth/o2/token")
MARKETPLACE = "ATVPDKIKX0DER"  # amazon.com
AMZ_TTL = 24 * 3600
PORT = int(os.environ.get("HDC_PORT", "8099"))
SERPAPI_URL = "https://serpapi.com/search.json"
ACCOUNT_URL = "https://serpapi.com/account.json"
MAX_PAGES = 10
PAGE_SIZE = 24  # maximo que permite Home Depot via SerpApi
SPECIAL_RE = re.compile(r"clearance|special buy|special values|on sale|liquidaci|rollback|reduced price", re.I)

RETAILERS = [("hd", "Home Depot"), ("lowes", "Lowe's"), ("wm", "Walmart")]
RNAME = dict(RETAILERS)
STORE_OPT = {"hd": "stores", "lowes": "lowes_stores", "wm": "walmart_stores"}
RALIAS = {"hd": "hd", "homedepot": "hd", "home depot": "hd", "lowes": "lowes", "lowe's": "lowes",
          "wm": "wm", "walmart": "wm"}

DEFAULT_KEYWORDS = (
    "tools,drill,saw,impact driver,faucet,lighting,ceiling fan,paint,storage,shelving,"
    "appliances,outdoor,grill,patio,smart home,plumbing,electrical,flooring,bath,kitchen,"
    "vacuum,generator,pressure washer,lawn mower,christmas"
)

_cache_lock = threading.Lock()
_sweep_lock = threading.Lock()
_sweep_file_lock = threading.Lock()
_account_cache = {"t": 0, "data": None}
_sweep_status = {"running": False, "progress": "", "started": 0, "rid": ""}


# ---------------------------------------------------------------- opciones
def load_options():
    try:
        with open(OPTIONS_FILE, encoding="utf-8") as f:
            opts = json.load(f)
    except (OSError, ValueError):
        opts = {}
    opts.setdefault("serpapi_key", "")
    opts.setdefault("zip", "33032")
    opts.setdefault("stores", "429:Homestead")
    opts.setdefault("lowes_stores", "2707:Homestead")
    opts.setdefault("walmart_stores", "5671:Homestead,2727:Florida City")
    opts.setdefault("cache_hours", 12)
    opts.setdefault("sweep_keywords", DEFAULT_KEYWORDS)
    opts.setdefault("sweep_store", "")
    opts.setdefault("sweep_hour", -1)
    opts.setdefault("sweep_pages", 1)
    opts.setdefault("sweep_retailers", "hd")
    opts.setdefault("sweep_use_clearance_filter", True)
    opts.setdefault("lowes_only_on_sale", True)
    opts.setdefault("walmart_only_walmart_seller", True)
    opts.setdefault("sp_client_id", "")
    opts.setdefault("sp_client_secret", "")
    opts.setdefault("sp_refresh_token", "")
    opts.setdefault("sp_seller_id", "")
    opts.setdefault("roi_tax_pct", 7.0)
    opts.setdefault("roi_prep_cost", 1.0)
    opts.setdefault("roi_max_items", 40)
    return opts


def parse_stores(text):
    stores = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        sid, _, name = part.partition(":")
        sid = sid.strip()
        if sid.isdigit():
            stores.append((sid, name.strip() or sid))
    return stores


def parse_keywords(text):
    out = []
    for k in (text or "").split(","):
        k = k.strip()
        if k and k.lower() not in (x.lower() for x in out):
            out.append(k)
    return out


def store_list(opts, rid=None):
    out = []
    for r, _ in RETAILERS:
        if rid and r != rid:
            continue
        for sid, name in parse_stores(opts.get(STORE_OPT[r])):
            out.append({"key": f"{r}:{sid}", "rid": r, "sid": sid, "name": name})
    return out


def resolve_targets(opts, sel):
    sel = (sel or "").strip()
    if sel.isdigit():
        sel = "hd:" + sel
    if sel == "all":
        return store_list(opts)
    if sel.startswith("r:"):
        return store_list(opts, sel[2:])
    return [s for s in store_list(opts) if s["key"] == sel]


def sweep_targets(opts, rid="hd"):
    """Tiendas del barrido. Home Depot usa sweep_store ('429', '429,6355', 'all' o vacio = primera).
    Lowe's y Walmart usan la primera tienda de su lista."""
    stores = store_list(opts, rid)
    if not stores:
        return []
    if rid != "hd":
        return stores[:1]
    sel = str(opts.get("sweep_store") or "").strip().lower()
    if not sel:
        return stores[:1]
    if sel == "all":
        return stores
    wanted = {s.strip() for s in sel.split(",")}
    return [s for s in stores if s["sid"] in wanted] or stores[:1]


def sweep_retailers(opts):
    out = []
    for k in parse_keywords(opts.get("sweep_retailers")):
        r = RALIAS.get(k.lower())
        if r and r not in out:
            out.append(r)
    return out


# ---------------------------------------------------------------- archivos json
def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[hd-clearance] no se pudo guardar {path}: {e}")


def cache_get(key, max_age):
    with _cache_lock:
        entry = _read_json(CACHE_FILE, {}).get(key)
    if entry and time.time() - entry.get("t", 0) < max_age:
        return entry.get("data")
    return None


def cache_put(key, data):
    with _cache_lock:
        cache = _read_json(CACHE_FILE, {})
        now = time.time()
        cache = {k: v for k, v in cache.items() if now - v.get("t", 0) < 7 * 86400}
        cache[key] = {"t": now, "data": data}
        _write_json(CACHE_FILE, cache)


# ---------------------------------------------------------------- SerpApi
def http_json(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "hd-clearance-ha-app/0.4"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _has_results(data):
    return any(data.get(k) for k in ("products", "organic_results"))


def serp_search(api_key, params, max_age):
    """Devuelve (data, desde_cache). Lanza RuntimeError con mensaje legible."""
    key = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()
    if max_age > 0:
        cached = cache_get(key, max_age)
        if cached is not None:
            return cached, True
    query = dict(params)
    query["api_key"] = api_key
    url = SERPAPI_URL + "?" + urllib.parse.urlencode(query)
    try:
        data = http_json(url)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8")).get("error", str(e))
        except Exception:  # noqa: BLE001
            msg = str(e)
        raise RuntimeError(f"SerpApi respondio error: {msg}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"No se pudo conectar con SerpApi: {e}") from None
    if data.get("error") and not _has_results(data):
        if "returned any results" in data["error"]:
            cache_put(key, data)
            return data, False
        raise RuntimeError(f"SerpApi: {data['error']}")
    cache_put(key, data)
    return data, False


def searches_left(api_key):
    now = time.time()
    if _account_cache["data"] is not None and now - _account_cache["t"] < 300:
        return _account_cache["data"]
    try:
        data = http_json(ACCOUNT_URL + "?" + urllib.parse.urlencode({"api_key": api_key}), timeout=15)
        left = data.get("total_searches_left")
    except Exception:  # noqa: BLE001
        left = None
    _account_cache.update(t=now, data=left)
    return left


def find_special_token(data):
    """Busca en los filtros de Home Depot un filtro tipo Clearance / Special Buy.

    Devuelve (nombre, token) o (None, None). Prefiere 'clearance'.
    """
    found = []

    def token_from(o):
        for k in ("hd_filter_tokens", "token", "value", "id"):
            v = o.get(k)
            if isinstance(v, (str, int)) and str(v).strip():
                return str(v)
        for k in ("serpapi_link", "link"):
            link = o.get(k)
            if isinstance(link, str) and "hd_filter_tokens=" in link:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
                if q.get("hd_filter_tokens"):
                    return q["hd_filter_tokens"][0]
        return None

    def walk(o):
        if isinstance(o, dict):
            name = str(o.get("name") or o.get("label") or o.get("title") or "")
            if name and SPECIAL_RE.search(name):
                tok = token_from(o)
                if tok:
                    found.append((name, tok))
            for v in o.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data.get("filters") or {})
    if not found:
        return None, None
    found.sort(key=lambda x: 0 if "clearance" in x[0].lower() else 1)
    return found[0]


def build_params(rid, kw, sid, opts, page, sweep=False):
    if rid == "hd":
        return {
            "engine": "home_depot",
            "country": "us",
            "q": kw,
            "store_id": sid,
            "delivery_zip": opts.get("zip", ""),
            "ps": PAGE_SIZE,
            "nao": page * PAGE_SIZE,
        }
    if rid == "lowes":
        params = {"engine": "lowes", "search_term": kw, "store_id": sid, "page": page + 1}
        if sweep and opts.get("lowes_only_on_sale", True):
            params["only_on_sale"] = "true"
        return params
    return {"engine": "walmart", "query": kw, "store_id": sid, "page": page + 1}


def extract_products(rid, data):
    if rid == "hd":
        return data.get("products") or []
    if rid == "lowes":
        return data.get("products") or data.get("organic_results") or []
    return data.get("organic_results") or []


def has_more(rid, data, products):
    if not products:
        return False
    if rid == "hd":
        return len(products) >= PAGE_SIZE
    return bool((data.get("serpapi_pagination") or {}).get("next"))


# ---------------------------------------------------------------- productos
def num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, dict):
        for k in ("value", "price", "amount", "extracted_value"):
            if k in v:
                return num(v[k])
        return None
    m = re.search(r"-?\d[\d,]*\.?\d*", str(v))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def first_thumb(p):
    th = p.get("thumbnails") or p.get("thumbnail")
    if isinstance(th, list) and th and isinstance(th[0], list):
        sizes = th[0]
        th = sizes[2] if len(sizes) > 2 else (sizes[-1] if sizes else None)  # ~300px
    while isinstance(th, list) and th:
        th = th[0]
    return th if isinstance(th, str) else None


def badge_names(p, key="badges"):
    out = []
    for b in p.get(key) or []:
        if isinstance(b, str):
            out.append(b)
        elif isinstance(b, dict):
            name = b.get("name") or b.get("label") or b.get("title") or b.get("text")
            if name:
                out.append(str(name))
    return out


def stock_info(p):
    pickup = p.get("pickup") or {}
    if not isinstance(pickup, dict):
        pickup = {}
    qty = pickup.get("quantity")
    if qty is None:
        qty = p.get("quantity") or p.get("stock")
    qty = num(qty)
    store = pickup.get("store_name") or ""
    return (int(qty) if qty is not None else None), store


def normalize(rid, p, st, keyword, opts, data=None):
    """Convierte un producto de cualquier tienda al mismo formato. Devuelve None si se descarta."""
    upc = ""
    if rid == "hd":
        price = num(p.get("price"))
        was = num(p.get("price_was") or p.get("old_price") or p.get("original_price"))
        saving = num(p.get("price_saving"))
        pct = num(p.get("percentage_off"))
        qty, pickup_store = stock_info(p)
        thumb = first_thumb(p)
        link = p.get("link") or ""
        pid = p.get("product_id")
        brand, model = p.get("brand") or "", p.get("model_number") or ""
        badges = badge_names(p)
    elif rid == "lowes":
        price = num(p.get("price"))
        was = num(p.get("price_was"))
        saving = num(p.get("price_saving"))
        pct = num(p.get("percentage_off"))
        ms = p.get("max_savings") or {}
        if pct is None and isinstance(ms, dict):
            pct = num(ms.get("percentage_off"))
        ful = p.get("fulfillment") or {}
        pk = ful.get("pickup") if isinstance(ful, dict) else None
        pk = pk if isinstance(pk, dict) else {}
        q = num(pk.get("quantity"))
        if q is None and pk.get("available") is False:
            q = 0
        qty = int(q) if q is not None else None
        info = (data or {}).get("search_information") or {}
        store = info.get("store") if isinstance(info, dict) else None
        pickup_store = (store or {}).get("name", "") if isinstance(store, dict) else ""
        thumb = p.get("image") if isinstance(p.get("image"), str) else first_thumb(p)
        link = p.get("link") or ""
        pid = p.get("item_number") or p.get("product_id")
        brand, model = p.get("brand") or "", p.get("model_number") or ""
        badges = badge_names(p) + badge_names(p, "promotions")
    else:  # walmart
        seller = str(p.get("seller_name") or "")
        if opts.get("walmart_only_walmart_seller", True) and seller and "walmart" not in seller.lower():
            return None  # vendedor externo: no esta en la tienda fisica
        po = p.get("primary_offer") or {}
        price = num(po.get("offer_price"))
        if price is None:
            price = num(po.get("min_price"))
        was = num(po.get("was_price"))
        saving, pct = None, None
        qty = 0 if p.get("out_of_stock") else None
        pickup_store = ""
        thumb = p.get("thumbnail") if isinstance(p.get("thumbnail"), str) else None
        link = p.get("product_page_url") or ""
        pid = p.get("us_item_id") or p.get("product_id")
        brand, model = "", ""
        badges = [str(p["special_offer_text"])] if p.get("special_offer_text") else []
        upc = str(p.get("upc") or "")

    if pct is None and price and was and was > price:
        pct = round((was - price) / was * 100, 1)
    if saving is None and price is not None and was and was > price:
        saving = round(was - price, 2)
    cents = int(round(price * 100)) % 100 if price is not None else None
    return {
        "retailer": rid,
        "id": str(pid or ""),
        "title": p.get("title") or "",
        "brand": brand,
        "model": model,
        "upc": upc,
        "link": link,
        "thumb": thumb,
        "price": price,
        "was": was,
        "saving": saving,
        "pct": pct or 0,
        "cents": cents,
        "qty": qty,
        "store_id": st["sid"],
        "store_key": st["key"],
        "store_name": pickup_store or st["name"],
        "badges": badges,
        "special": any(SPECIAL_RE.search(b) for b in badges),
        "keyword": keyword,
    }


def fetch(api_key, opts, st, kw, pages, max_age, extra=None, sweep=False):
    """Busca una palabra en una tienda. Devuelve (items, usadas, desde_cache, primera_respuesta)."""
    items, used, cached, first = [], 0, 0, None
    for page in range(pages):
        params = build_params(st["rid"], kw, st["sid"], opts, page, sweep)
        if extra:
            params.update(extra)
        data, from_cache = serp_search(api_key, params, max_age)
        cached += from_cache
        used += not from_cache
        if first is None:
            first = data
        products = extract_products(st["rid"], data)
        for p in products:
            it = normalize(st["rid"], p, st, kw, opts, data)
            if it:
                items.append(it)
        if not has_more(st["rid"], data, products):
            break
    return items, used, cached, first


def add_unique(dest, seen, items):
    for it in items:
        k = (it["retailer"], it["id"] or it["title"], it["store_id"])
        if k not in seen:
            seen.add(k)
            dest.append(it)


def matches(item, f):
    if item.get("price") is None:
        return False
    if f["endings"] and item.get("cents") not in f["endings"]:
        return False
    if f["min_pct"] and (item.get("pct") or 0) < f["min_pct"]:
        return False
    if f["max_price"] and item["price"] > f["max_price"]:
        return False
    if f["stock"] and not (item.get("qty") and item["qty"] > 0):
        return False
    if f["special"] and not item.get("special"):
        return False
    s = f["store"]
    if s and s != "all":
        rid = item.get("retailer", "hd")
        if s.startswith("r:"):
            if rid != s[2:]:
                return False
        else:
            if s.isdigit():
                s = "hd:" + s
            key = item.get("store_key") or f"{rid}:{item.get('store_id')}"
            if key != s:
                return False
    return True


def read_filters(form):
    return {
        "endings": {int(e) for e in form.get("end_list", []) if e.isdigit()},
        "min_pct": num(form.get("min_pct")),
        "max_price": num(form.get("max_price")),
        "stock": form.get("stock") == "1",
        "special": form.get("special") == "1",
        "store": form.get("store", ""),
        "roi_min": num(form.get("roi_min")),
        "sort": form.get("sort", ""),
        "sellable": form.get("sellable") == "1",
    }


def finalize(items, f, amz, opts):
    """Filtros que dependen de Amazon (ROI, se puede vender) y orden."""
    out = []
    for it in items:
        if not matches(it, f):
            continue
        e = amz.get(amz_key(it))
        r = roi_calc(it, e, opts)
        it["_roi"] = r[2] if r else None
        if f.get("roi_min") is not None and (it["_roi"] is None or it["_roi"] < f["roi_min"]):
            continue
        if f.get("sellable") and not (e and e.get("restricted") is False):
            continue
        out.append(it)
    if f.get("sort") == "roi":
        out.sort(key=lambda it: (it["_roi"] is None, -(it["_roi"] or 0)))
    elif f.get("sort") == "price":
        out.sort(key=lambda it: it.get("price") or 0)
    else:
        sort_items(out)
    return out


def sort_items(items):
    items.sort(key=lambda it: (-(it.get("pct") or 0), it.get("price") or 0))
    return items


# ---------------------------------------------------------------- busqueda manual
def run_search(opts, form):
    api_key = opts.get("serpapi_key", "").strip()
    if not api_key:
        raise RuntimeError("Falta la API key de SerpApi. Ponla en la pestaña Configuration de la app.")
    targets = resolve_targets(opts, form.get("store", ""))
    if not targets:
        raise RuntimeError("Tienda no valida. Revisa las tiendas en Configuration.")
    keywords = parse_keywords(form.get("q", ""))[:5]
    if not keywords:
        raise RuntimeError("Escribe al menos una palabra para buscar (ej: drill, faucet, light).")
    pages = max(1, min(MAX_PAGES, int(num(form.get("pages")) or 1)))
    max_age = 0 if form.get("fresh") == "1" else float(opts.get("cache_hours") or 12) * 3600

    items, seen, used, cached, errors = [], set(), 0, 0, []
    for kw in keywords:
        for st in targets:
            try:
                its, u, c, _ = fetch(api_key, opts, st, kw, pages, max_age)
            except RuntimeError as e:
                errors.append(f"{kw} @ {RNAME[st['rid']]} {st['name']}: {e}")
                continue
            used += u
            cached += c
            add_unique(items, seen, its)
    return items, used, cached, errors


# ---------------------------------------------------------------- barridos
def load_sweep():
    d = _read_json(SWEEP_FILE, {})
    if "items" in d and "r" not in d:  # formato v0.2 (solo Home Depot)
        for it in d.get("items", []):
            it.setdefault("retailer", "hd")
            it.setdefault("store_key", f"hd:{it.get('store_id', '')}")
        d = {"r": {"hd": d}}
    d.setdefault("r", {})
    return d


def save_sweep(rid, result):
    with _sweep_file_lock:
        d = load_sweep()
        d["r"][rid] = result
        _write_json(SWEEP_FILE, d)


def run_sweep(opts, reason="manual", rid="hd"):
    """Recorre las categorias del barrido en una cadena y guarda los productos."""
    if not _sweep_lock.acquire(blocking=False):
        return False
    try:
        api_key = opts.get("serpapi_key", "").strip()
        targets = sweep_targets(opts, rid)
        keywords = parse_keywords(opts.get("sweep_keywords"))
        pages = max(1, min(5, int(num(opts.get("sweep_pages")) or 1)))
        use_filter = rid == "hd" and bool(opts.get("sweep_use_clearance_filter", True))
        max_age = 20 * 3600  # reutiliza resultados de menos de 20 h
        _sweep_status.update(running=True, started=time.time(), progress="iniciando", rid=rid)
        print(f"[hd-clearance] barrido {RNAME[rid]} ({reason}): {len(keywords)} categorias x {len(targets)} tiendas")

        items, seen, used, cached, errors = [], set(), 0, 0, []
        token_name, token, token_failed = None, None, False
        total = len(keywords) * len(targets)
        n = 0
        stop = False
        if not api_key:
            errors.append("Falta la API key de SerpApi en Configuration.")
            stop = True
        if not targets:
            errors.append(f"No hay tiendas de {RNAME[rid]} en Configuration.")
            stop = True
        for kw in keywords:
            if stop:
                break
            for st in targets:
                n += 1
                _sweep_status["progress"] = f"{n}/{total}: {kw} @ {RNAME[rid]} {st['name']}"
                extra = {"hd_filter_tokens": token} if (token and use_filter) else None
                try:
                    its, u, c, first = fetch(api_key, opts, st, kw, pages, max_age, extra, sweep=True)
                    used += u
                    cached += c
                    if extra and not its and not token_failed:
                        token_failed, token = True, None
                        print(f"[hd-clearance] filtro '{token_name}' sin resultados en '{kw}'; se desactiva")
                        its, u, c, first = fetch(api_key, opts, st, kw, pages, max_age, None, sweep=True)
                        used += u
                        cached += c
                except RuntimeError as e:
                    errors.append(f"{kw} @ {st['name']}: {e}")
                    if "Invalid API key" in str(e) or "run out" in str(e).lower():
                        stop = True
                        break
                    continue
                if use_filter and token is None and not token_failed and first:
                    token_name, token = find_special_token(first)
                    if token:
                        print(f"[hd-clearance] filtro detectado: {token_name} ({token})")
                add_unique(items, seen, its)

        result = {
            "t": time.time(),
            "day": time.strftime("%Y-%m-%d"),
            "reason": reason,
            "stores": [[s["sid"], s["name"]] for s in targets],
            "keywords": keywords,
            "items": sort_items(items),
            "used": used,
            "cached": cached,
            "errors": errors,
            "filter": token_name if (token and not token_failed) else None,
        }
        save_sweep(rid, result)
        print(f"[hd-clearance] barrido {RNAME[rid]} listo: {len(items)} productos, {used} busquedas, {len(errors)} errores")
        return True
    finally:
        _sweep_status.update(running=False, progress="", rid="")
        _sweep_lock.release()


def start_sweep_thread(opts, reason, rid):
    if _sweep_status["running"]:
        return False
    threading.Thread(target=run_sweep, args=(opts, reason, rid), daemon=True).start()
    return True


def scheduler_loop():
    while True:
        try:
            opts = load_options()
            h = num(opts.get("sweep_hour"))
            hour = int(h) if h is not None else -1
            if hour >= 0 and opts.get("serpapi_key"):
                now = time.localtime()
                today = time.strftime("%Y-%m-%d", now)
                if now.tm_hour == hour and not _sweep_status["running"]:
                    done = load_sweep()["r"]
                    for rid in sweep_retailers(opts):
                        if (done.get(rid) or {}).get("day") != today:
                            run_sweep(opts, reason="programado", rid=rid)
        except Exception as e:  # noqa: BLE001
            print(f"[hd-clearance] error en el programador: {e!r}")
        time.sleep(60)


# ---------------------------------------------------------------- Amazon SP-API (ROI)
_sp_token = {"value": None, "exp": 0}
_sp_lock = threading.Lock()
_sp_last = {}
_amz_lock = threading.Lock()
_roi_lock = threading.Lock()
_roi_status = {"running": False, "progress": ""}

SP_PACE = {  # segundos minimos entre llamadas, segun los limites de Amazon
    "catalog": 0.6,
    "offers": 10.5,
    "fees": 2.2,
    "restrictions": 0.25,
}


def sp_configured(opts):
    return all(str(opts.get(k) or "").strip() for k in ("sp_client_id", "sp_client_secret", "sp_refresh_token"))


def _sp_pace(kind):
    wait = SP_PACE.get(kind, 0.5) - (time.time() - _sp_last.get(kind, 0))
    if wait > 0:
        time.sleep(wait)
    _sp_last[kind] = time.time()


def sp_access_token(opts, force=False):
    with _sp_lock:
        if not force and _sp_token["value"] and time.time() < _sp_token["exp"] - 120:
            return _sp_token["value"]
        body = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": str(opts.get("sp_refresh_token") or "").strip(),
            "client_id": str(opts.get("sp_client_id") or "").strip(),
            "client_secret": str(opts.get("sp_client_secret") or "").strip(),
        }).encode()
        req = urllib.request.Request(LWA_URL, data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode("utf-8")).get("error_description", str(e))
            except Exception:  # noqa: BLE001
                msg = str(e)
            raise RuntimeError(f"Amazon rechazo las credenciales (revisa Client ID, Secret y Refresh Token): {msg}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise RuntimeError(f"No se pudo conectar con Amazon: {e}") from None
        _sp_token.update(value=data.get("access_token"), exp=time.time() + int(data.get("expires_in", 3600)))
        return _sp_token["value"]


def sp_call(opts, kind, method, path, params=None, body=None):
    url = SP_ENDPOINT + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    refreshed = False
    for attempt in range(4):
        _sp_pace(kind)
        token = sp_access_token(opts, force=refreshed)
        req = urllib.request.Request(url, data=data, method=method, headers={
            "x-amz-access-token": token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "HDClearance/0.4 (Language=Python)",
        })
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            if e.code == 429 or e.code >= 500:
                time.sleep([3, 8, 15, 30][attempt])
                continue
            if e.code in (401, 403) and not refreshed and "token" in raw.lower():
                refreshed = True
                continue
            if e.code == 404:
                try:
                    return json.loads(raw)
                except ValueError:
                    return {}
            try:
                errs = json.loads(raw).get("errors") or []
                msg = "; ".join(str(x.get("message") or x.get("code")) for x in errs) or raw[:200]
            except ValueError:
                msg = raw[:200]
            raise RuntimeError(f"Amazon {e.code}: {msg}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < 3:
                time.sleep(3)
                continue
            raise RuntimeError(f"No se pudo conectar con Amazon: {e}") from None
    raise RuntimeError("Amazon esta limitando las consultas (429). Intenta en unos minutos.")


def amz_key(it):
    return f"{it.get('retailer', 'hd')}:{it.get('id') or it.get('title', '')[:60]}"


def load_amz():
    return _read_json(AMZ_FILE, {})


def save_amz_entries(entries):
    with _amz_lock:
        d = load_amz()
        now = time.time()
        d = {k: v for k, v in d.items() if now - v.get("t", 0) < 14 * 86400}
        d.update(entries)
        _write_json(AMZ_FILE, d)


def _alnum(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _summary(c):
    s = c.get("summaries") or [{}]
    return s[0] if s else {}


def _rank(c):
    for sr in c.get("salesRanks") or []:
        for grp in ("displayGroupRanks", "classificationRanks"):
            ranks = sr.get(grp) or []
            if ranks:
                return ranks[0].get("rank"), ranks[0].get("title", "")
    return None, ""


def _catalog_entry(c, match):
    s = _summary(c)
    rank, cat = _rank(c)
    return {"asin": c.get("asin"), "amz_title": s.get("itemName", ""), "match": match, "rank": rank, "rank_cat": cat}


def match_by_upc(opts, items):
    """Busca hasta 20 UPC a la vez. Devuelve {amz_key: entrada}."""
    out = {}
    upcs = {}
    for it in items:
        u = re.sub(r"\D", "", it.get("upc") or "")
        if u:
            upcs[u.lstrip("0")] = it
    keys = list(upcs)
    for i in range(0, len(keys), 20):
        chunk = keys[i:i + 20]
        res = sp_call(opts, "catalog", "GET", "/catalog/2022-04-01/items", {
            "marketplaceIds": MARKETPLACE, "identifiersType": "UPC",
            "identifiers": ",".join(re.sub(r"\D", "", upcs[k]["upc"]) for k in chunk),
            "includedData": "summaries,salesRanks,identifiers", "pageSize": 20,
        })
        for c in res.get("items") or []:
            ids = []
            for grp in c.get("identifiers") or []:
                ids += [str(x.get("identifier", "")).lstrip("0") for x in grp.get("identifiers") or []]
            for k in chunk:
                if k in ids and amz_key(upcs[k]) not in out:
                    out[amz_key(upcs[k])] = _catalog_entry(c, "UPC")
    return out


def match_by_keywords(opts, it):
    model = (it.get("model") or "").strip()
    brand = (it.get("brand") or "").strip()
    kw = f"{brand} {model}".strip() if model else (it.get("title") or "")[:90]
    kw = kw.replace(",", " ")
    if not kw:
        return None
    res = sp_call(opts, "catalog", "GET", "/catalog/2022-04-01/items", {
        "marketplaceIds": MARKETPLACE, "keywords": kw,
        "includedData": "summaries,salesRanks", "pageSize": 5,
    })
    cands = res.get("items") or []
    if not cands:
        return None
    if model:
        m = _alnum(model)
        for c in cands:
            s = _summary(c)
            if m and m in (_alnum(s.get("modelNumber")), _alnum(s.get("partNumber"))):
                return _catalog_entry(c, "modelo")
        for c in cands:
            if m and len(m) >= 4 and m in _alnum(_summary(c).get("itemName")):
                return _catalog_entry(c, "modelo en titulo")
        return None  # sin coincidencia segura: mejor no adivinar
    return _catalog_entry(cands[0], "aprox")


def _money_amt(m):
    return num((m or {}).get("Amount")) if isinstance(m, dict) else None


def fetch_offers(opts, asins):
    out = {}
    for i in range(0, len(asins), 20):
        chunk = asins[i:i + 20]
        body = {"requests": [{
            "uri": f"/products/pricing/v0/items/{a}/offers", "method": "GET",
            "MarketplaceId": MARKETPLACE, "ItemCondition": "New", "CustomerType": "Consumer",
        } for a in chunk]}
        res = sp_call(opts, "offers", "POST", "/batches/products/pricing/v0/itemOffers", body=body)
        for r in res.get("responses") or []:
            asin = (r.get("request") or {}).get("Asin")
            payload = ((r.get("body") or {}).get("payload")) or {}
            summ = payload.get("Summary") or {}
            price = None
            for bb in summ.get("BuyBoxPrices") or []:
                if str(bb.get("condition", "")).lower() == "new":
                    price = _money_amt(bb.get("LandedPrice")) or _money_amt(bb.get("ListingPrice"))
                    break
            if price is None:
                lows = [(_money_amt(lp.get("LandedPrice")) or _money_amt(lp.get("ListingPrice")))
                        for lp in summ.get("LowestPrices") or [] if str(lp.get("condition", "")).lower() == "new"]
                lows = [x for x in lows if x]
                price = min(lows) if lows else None
            fba = sum(int(o.get("OfferCount") or 0) for o in summ.get("NumberOfOffers") or []
                      if str(o.get("fulfillmentChannel", "")).lower() == "amazon")
            if asin:
                out[asin] = {"amz_price": price, "offers": summ.get("TotalOfferCount"), "fba_offers": fba}
    return out


def fetch_fees(opts, prices):
    """prices: {asin: precio}. Devuelve {asin: fee total FBA}."""
    out = {}
    pairs = [(a, p) for a, p in prices.items() if p]
    for i in range(0, len(pairs), 20):
        body = [{
            "FeesEstimateRequest": {
                "MarketplaceId": MARKETPLACE, "IsAmazonFulfilled": True, "Identifier": a,
                "PriceToEstimateFees": {"ListingPrice": {"CurrencyCode": "USD", "Amount": round(p, 2)}},
            },
            "IdType": "ASIN", "IdValue": a,
        } for a, p in pairs[i:i + 20]]
        res = sp_call(opts, "fees", "POST", "/products/fees/v0/feesEstimate", body=body)
        for r in res if isinstance(res, list) else []:
            ident = r.get("FeesEstimateIdentifier") or {}
            fee = _money_amt(((r.get("FeesEstimate") or {}).get("TotalFeesEstimate")))
            if r.get("Status") == "Success" and ident.get("IdValue"):
                out[ident["IdValue"]] = fee
    return out


def fetch_restriction(opts, asin):
    seller = str(opts.get("sp_seller_id") or "").strip()
    if not seller:
        return None, ""
    res = sp_call(opts, "restrictions", "GET", "/listings/2021-08-01/restrictions", {
        "asin": asin, "sellerId": seller, "marketplaceIds": MARKETPLACE, "conditionType": "new_new",
    })
    rs = res.get("restrictions") or []
    if not rs:
        return False, ""
    reasons = rs[0].get("reasons") or [{}]
    return True, str(reasons[0].get("reasonCode") or reasons[0].get("message") or "restringido")


def run_roi(opts, items):
    """Busca en Amazon los productos indicados y guarda precio, fees, BSR y restricciones."""
    if not _roi_lock.acquire(blocking=False):
        return False
    try:
        _roi_status.update(running=True, progress="buscando productos en Amazon")
        entries, errors = {}, []
        now = time.time()
        try:
            upc_items = [it for it in items if it.get("upc")]
            if upc_items:
                entries.update(match_by_upc(opts, upc_items))
            for n, it in enumerate(items, 1):
                k = amz_key(it)
                if k in entries:
                    continue
                _roi_status["progress"] = f"buscando en Amazon {n}/{len(items)}"
                e = match_by_keywords(opts, it)
                entries[k] = e or {"asin": None, "match": "sin coincidencia"}
            asins = sorted({e["asin"] for e in entries.values() if e.get("asin")})
            _roi_status["progress"] = f"precios de {len(asins)} productos (Amazon permite pocos por minuto)"
            offers = fetch_offers(opts, asins) if asins else {}
            _roi_status["progress"] = "calculando fees de FBA"
            fees = fetch_fees(opts, {a: (offers.get(a) or {}).get("amz_price") for a in asins}) if asins else {}
            restr = {}
            if str(opts.get("sp_seller_id") or "").strip():
                for n, a in enumerate(asins, 1):
                    _roi_status["progress"] = f"revisando si puedes vender {n}/{len(asins)}"
                    try:
                        restr[a] = fetch_restriction(opts, a)
                    except RuntimeError as ex:
                        restr[a] = (None, str(ex)[:80])
            for k, e in entries.items():
                a = e.get("asin")
                e.update(offers.get(a) or {})
                e["fees"] = fees.get(a)
                if a in restr:
                    e["restricted"], e["reason"] = restr[a]
                e["t"] = now
        except RuntimeError as ex:
            errors.append(str(ex))
            print(f"[hd-clearance] ROI: {ex}")
        if entries:
            for e in entries.values():
                e.setdefault("t", now)
            save_amz_entries(entries)
        _roi_status["last_error"] = errors[0] if errors else ""
        print(f"[hd-clearance] ROI listo: {len(entries)} productos, {len(errors)} errores")
        return True
    finally:
        _roi_status.update(running=False, progress="")
        _roi_lock.release()


def start_roi_thread(opts, items):
    if _roi_status["running"]:
        return False
    threading.Thread(target=run_roi, args=(opts, items), daemon=True).start()
    return True


def roi_calc(it, e, opts):
    """Devuelve (costo, ganancia, roi%) o None si faltan datos."""
    if not e or not e.get("asin") or e.get("amz_price") is None or e.get("fees") is None or it.get("price") is None:
        return None
    tax = float(num(opts.get("roi_tax_pct")) or 0)
    prep = float(num(opts.get("roi_prep_cost")) or 0)
    cost = it["price"] * (1 + tax / 100) + prep
    profit = e["amz_price"] - e["fees"] - cost
    return cost, profit, (profit / cost * 100 if cost > 0 else None)


# ---------------------------------------------------------------- HTML
CSS = """
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#111;color:#eee}
header{background:#f96302;color:#fff;padding:10px 16px;font-weight:700;font-size:18px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header a{color:#fff;font-size:14px;font-weight:600;text-decoration:none;padding:4px 10px;border-radius:6px;background:rgba(0,0,0,.18)}
header a.on{background:#fff;color:#f96302}
form{padding:12px 16px;display:grid;gap:10px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));background:#1b1b1b}
label{font-size:12px;color:#aaa;display:flex;flex-direction:column;gap:4px}
input,select{font-size:16px;padding:8px;border-radius:8px;border:1px solid #333;background:#222;color:#eee}
.chk{flex-direction:row;align-items:center;gap:6px;font-size:14px;color:#ddd}
button,.btn{font-size:15px;padding:10px;border:0;border-radius:8px;background:#f96302;color:#fff;font-weight:700;text-align:center;text-decoration:none}
.btn-hd{background:#8a3a00}.btn-lowes{background:#004990}.btn-wm{background:#0071ce}
.info{padding:6px 16px;font-size:13px;color:#aaa}.err{padding:4px 16px;color:#ff8a80;font-size:13px}
.run{padding:10px 16px;background:#263238;color:#80deea;font-size:14px}
.grid{display:grid;gap:10px;padding:12px 16px;grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}
.card{background:#1e1e1e;border-radius:12px;padding:10px;display:flex;gap:10px}
.card img{width:84px;height:84px;object-fit:contain;background:#fff;border-radius:8px;flex:none}
.t{font-size:13px;line-height:1.3;max-height:3.9em;overflow:hidden}
.p{font-size:20px;font-weight:700;color:#ffb74d}.was{text-decoration:line-through;color:#888;font-size:13px;margin-left:6px}
.badge{display:inline-block;background:#2e7d32;color:#fff;border-radius:6px;padding:1px 6px;font-size:12px;margin-left:6px}
.end{background:#c62828}.sp{background:#6a1b9a}.s{font-size:12px;color:#aaa}.links a{color:#4fc3f7;font-size:12px;margin-right:10px}
.rt{display:inline-block;border-radius:5px;padding:0 6px;font-size:11px;font-weight:700;color:#fff;margin-right:6px}
.rt-hd{background:#f96302}.rt-lowes{background:#004990}.rt-wm{background:#0071ce}
.amz{margin-top:4px;padding:4px 6px;border-radius:6px;background:#2a2a2a;font-size:12px;color:#ddd}
.amz b.pos{color:#69f0ae}.amz b.neg{color:#ff8a80}.lock{color:#ffb74d}.okv{color:#69f0ae}
.btn-roi{background:#2e7d32}
"""


def esc(v):
    return html.escape(str(v if v is not None else ""), quote=True)


def money(v):
    return "$" + f"{v:,.2f}" if v is not None else ""


def page(title_view, body, refresh=None, refresh_url="?view=deals"):
    nav = (
        f"<a href='?view=deals' class='{'on' if title_view == 'deals' else ''}'>Mejores ofertas</a>"
        f"<a href='?view=search' class='{'on' if title_view == 'search' else ''}'>Buscar</a>"
    )
    meta = f"<meta http-equiv='refresh' content='{refresh};url={esc(refresh_url)}'>" if refresh else ""
    return (
        "<!doctype html><html lang='es'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"{meta}<title>HD Clearance</title><style>{CSS}</style></head><body>"
        f"<header>HD Clearance {nav}</header>{body}</body></html>"
    )


def store_options(opts, sel, include_all=True):
    out = []
    if include_all:
        out.append(("all", "Todas mis tiendas"))
    for rid, rname in RETAILERS:
        stores = store_list(opts, rid)
        if not stores:
            continue
        if len(stores) > 1:
            out.append((f"r:{rid}", f"{rname}: todas"))
        for s in stores:
            out.append((s["key"], f"{rname} · {s['sid']} - {s['name']}"))
    return "".join(
        f'<option value="{esc(v)}"{" selected" if v == sel else ""}>{esc(t)}</option>' for v, t in out
    )


def filter_fields(form, opts, default_sel="all"):
    sel = form.get("store", default_sel)
    if sel.isdigit():
        sel = "hd:" + sel
    endings_sel = set(form.get("end_list", []))
    end_boxes = "".join(
        f'<label class="chk"><input type="checkbox" name="end" value="{e}"{" checked" if e in endings_sel else ""}>.{e}</label>'
        for e in ("06", "03", "01", "00", "97")
    )
    chk = lambda name: " checked" if form.get(name) == "1" else ""  # noqa: E731
    return (
        f"<label>Tienda<select name='store'>{store_options(opts, sel)}</select></label>"
        f"<label>% descuento minimo<input name='min_pct' type='number' min='0' max='100' value='{esc(form.get('min_pct', ''))}'></label>"
        f"<label>Precio maximo $<input name='max_price' type='number' min='0' step='0.01' value='{esc(form.get('max_price', ''))}'></label>"
        f"<label>Precio termina en<span style='display:flex;gap:10px;flex-wrap:wrap'>{end_boxes}</span></label>"
        f"<label class='chk'><input type='checkbox' name='stock' value='1'{chk('stock')}>Solo con stock en tienda</label>"
        f"<label class='chk'><input type='checkbox' name='special' value='1'{chk('special')}>Solo con etiqueta Clearance / Special Buy / Rollback</label>"
        f"<label>ROI minimo % (Amazon)<input name='roi_min' type='number' step='1' value='{esc(form.get('roi_min', ''))}'></label>"
        f"<label class='chk'><input type='checkbox' name='sellable' value='1'{chk('sellable')}>Solo los que puedo vender en Amazon</label>"
        "<label>Ordenar por<select name='sort'>"
        + "".join(
            f'<option value="{v}"{" selected" if form.get("sort", "") == v else ""}>{t}</option>'
            for v, t in (("", "Mayor % descuento"), ("roi", "Mayor ROI Amazon"), ("price", "Precio mas bajo"))
        )
        + "</select></label>"
    )


def amz_block(it, e, opts):
    if not e:
        return ""
    if not e.get("asin"):
        return "<div class='amz'>Amazon: no encontre el mismo producto</div>"
    parts = [f"<a href='https://www.amazon.com/dp/{esc(e['asin'])}' target='_blank' rel='noopener'>{esc(e['asin'])}</a>"]
    if e.get("amz_price") is not None:
        parts.append(f"precio {money(e['amz_price'])}")
    else:
        parts.append("sin precio Buy Box")
    if e.get("fees") is not None:
        parts.append(f"fees {money(e['fees'])}")
    r = roi_calc(it, e, opts)
    if r:
        cls = "pos" if r[1] > 0 else "neg"
        parts.append(f"ganancia <b class='{cls}'>{money(r[1])}</b> · ROI <b class='{cls}'>{r[2]:.0f}%</b>")
    if e.get("rank"):
        parts.append(f"BSR #{int(e['rank']):,} {esc(e.get('rank_cat', ''))}")
    if e.get("offers") is not None:
        parts.append(f"{e['offers']} vendedores ({e.get('fba_offers', 0)} FBA)")
    if e.get("restricted") is True:
        parts.append(f"<span class='lock'>🔒 {esc(e.get('reason', 'restringido'))}</span>")
    elif e.get("restricted") is False:
        parts.append("<span class='okv'>✅ puedes vender</span>")
    if e.get("match") and e["match"] not in ("UPC", "modelo"):
        parts.append(f"<i>coincidencia: {esc(e['match'])}</i>")
    return "<div class='amz'>" + " · ".join(parts) + "</div>"


def card(it, amz=None, opts=None):
    rid = it.get("retailer", "hd")
    q = it.get("upc") or f"{it.get('brand', '')} {it.get('model', '')}".strip() or it.get("title", "")[:80]
    amz_q = urllib.parse.quote_plus(q)
    img = f"<img src='{esc(it['thumb'])}' loading='lazy' alt=''>" if it.get("thumb") else "<img alt=''>"
    pct = it.get("pct") or 0
    badge = f"<span class='badge'>-{pct:.0f}%</span>" if pct else ""
    cents = it.get("cents")
    end_badge = f"<span class='badge end'>.{cents:02d}</span>" if cents in (6, 3, 1) else ""
    sp = "".join(f"<span class='badge sp'>{esc(b)}</span>" for b in it.get("badges", []) if SPECIAL_RE.search(b))
    stock = f"{it['qty']} en stock" if it.get("qty") is not None else "stock ?"
    was = it.get("was")
    was_html = money(was) if was and was > (it.get("price") or 0) else ""
    kw = f" · {esc(it['keyword'])}" if it.get("keyword") else ""
    return (
        "<div class='card'>"
        f"{img}<div style='min-width:0'>"
        f"<div class='t'><span class='rt rt-{esc(rid)}'>{esc(RNAME.get(rid, rid))}</span>{esc(it.get('title'))}</div>"
        f"<div><span class='p'>{money(it.get('price'))}</span><span class='was'>{was_html}</span>{badge}{end_badge}{sp}</div>"
        f"<div class='s'>{esc(stock)} · {esc(it.get('store_name'))} (#{esc(it.get('store_id'))}){kw}</div>"
        f"<div class='s'>{esc(it.get('brand'))} {esc(it.get('model'))}</div>"
        "<div class='links'>"
        f"<a href='{esc(it.get('link'))}' target='_blank' rel='noopener'>{esc(RNAME.get(rid, 'Tienda'))}</a>"
        f"<a href='https://www.amazon.com/s?k={amz_q}' target='_blank' rel='noopener'>Amazon</a>"
        f"<a href='https://keepa.com/#!search/1-{amz_q}' target='_blank' rel='noopener'>Keepa</a>"
        "</div>"
        f"{amz_block(it, (amz or {}).get(amz_key(it)), opts or {})}"
        "</div></div>"
    )


def searches_line(opts):
    if not opts.get("serpapi_key"):
        return "<div class='err'>Falta la API key de SerpApi: ponla en la pestaña Configuration de la app.</div>"
    left = searches_left(opts["serpapi_key"])
    return f"<div class='info'>Busquedas SerpApi restantes este mes: <b>{esc(left)}</b></div>" if left is not None else ""


def render_search(opts, form, results=None, error=None):
    hd = store_list(opts, "hd")
    default = hd[0]["key"] if hd else (store_list(opts)[0]["key"] if store_list(opts) else "all")
    body = [
        "<form method='get'><input type='hidden' name='view' value='search'>",
        f"<label>Buscar (separa con comas)<input name='q' value='{esc(form.get('q', ''))}' placeholder='drill, faucet, ceiling fan'></label>",
        filter_fields(form, opts, default),
        f"<label>Paginas por busqueda (1-{MAX_PAGES})<input name='pages' type='number' min='1' max='{MAX_PAGES}' value='{esc(form.get('pages', '1'))}'></label>",
        f"<label class='chk'><input type='checkbox' name='fresh' value='1'{' checked' if form.get('fresh') == '1' else ''}>Ignorar cache (gasta busquedas)</label>",
        "<button type='submit'>Buscar</button></form>",
        "<div class='info'>Cada palabra × tienda × pagina = 1 busqueda. 'Todas mis tiendas' busca en todas a la vez.</div>",
        searches_line(opts),
    ]
    if error:
        body.append(f"<div class='err'>{esc(error)}</div>")
    if results is not None:
        items, used, cached, errors, shown = results
        amz = load_amz()
        body.append(
            f"<div class='info'>{len(shown)} de {len(items)} productos cumplen los filtros · "
            f"{used} busquedas usadas · {cached} desde cache</div>"
        )
        body += [f"<div class='err'>{esc(e)}</div>" for e in errors]
        body.append("<div class='grid'>" + "".join(card(it, amz, opts) for it in shown) + "</div>")
    return page("search", "".join(body))


def collect_sweep_items(sweep):
    items = []
    for rid, _ in RETAILERS:
        for it in (sweep.get(rid) or {}).get("items", []):
            it.setdefault("retailer", rid)
            items.append(it)
    return items


def roi_candidates(opts, shown, amz):
    """Primeros productos del filtro actual sin datos recientes de Amazon."""
    limit = int(num(opts.get("roi_max_items")) or 40)
    now = time.time()
    out, seen = [], set()
    for it in shown:
        k = amz_key(it)
        if k in seen:
            continue
        seen.add(k)
        e = amz.get(k)
        if e and now - e.get("t", 0) < AMZ_TTL:
            continue
        out.append(it)
        if len(out) >= limit:
            break
    return out


def render_deals(opts, form, notice=None, query=""):
    sweep = load_sweep()["r"]
    amz = load_amz()
    keywords = parse_keywords(opts.get("sweep_keywords"))
    pages = max(1, min(5, int(num(opts.get("sweep_pages")) or 1)))
    h = num(opts.get("sweep_hour"))
    auto = sweep_retailers(opts)
    if h is not None and h >= 0 and auto:
        sched = f"todos los dias a las {int(h)}:00 ({', '.join(RNAME[r] for r in auto)})"
    else:
        sched = "desactivado (solo a mano)"
    running = _sweep_status["running"] or _roi_status["running"]

    body = []
    if _sweep_status["running"]:
        body.append(
            f"<div class='run'>⏳ Barrido {esc(RNAME.get(_sweep_status['rid'], ''))} en curso… "
            f"{esc(_sweep_status['progress'])} (esta pagina se actualiza sola)</div>"
        )
    if _roi_status["running"]:
        body.append(f"<div class='run'>⏳ Consultando Amazon… {esc(_roi_status['progress'])}</div>")
    elif _roi_status.get("last_error"):
        body.append(f"<div class='err'>Amazon: {esc(_roi_status['last_error'])}</div>")
    if notice:
        body.append(f"<div class='run'>{esc(notice)}</div>")

    f = read_filters(form)
    items = collect_sweep_items(sweep)
    shown = finalize(items, f, amz, opts)
    q = "&".join(p for p in query.split("&") if p and not p.startswith(("roi=", "sweep="))) or "view=deals"
    rurl = "?" + q

    buttons = []
    for rid, rname in RETAILERS:
        targets = sweep_targets(opts, rid)
        if targets:
            cost = len(keywords) * len(targets) * pages
            buttons.append(f"<a class='btn btn-{rid}' href='?view=deals&sweep={rid}'>Barrer {esc(rname)} (~{cost})</a>")
    if sp_configured(opts) and shown:
        n = len(roi_candidates(opts, shown, amz))
        if n:
            buttons.append(f"<a class='btn btn-roi' href='?{esc(q)}&roi=1'>Calcular ROI Amazon ({n} de este filtro)</a>")
    body += [
        "<form method='get'><input type='hidden' name='view' value='deals'>",
        filter_fields(form, opts),
        "<button type='submit'>Filtrar</button>",
        "".join(buttons),
        "</form>",
        searches_line(opts),
        f"<div class='info'>Barrido automatico: {esc(sched)} · {len(keywords)} categorias × {pages} pag "
        "por tienda (lo repetido en menos de 20 h sale del cache)</div>",
    ]
    if not sp_configured(opts):
        body.append("<div class='info'>ROI de Amazon: pon Client ID, Client Secret y Refresh Token en Configuration.</div>")
    else:
        body.append(
            f"<div class='info'>ROI = (precio Amazon - fees FBA - costo) / costo · costo = precio tienda + "
            f"{esc(opts.get('roi_tax_pct'))}% tax + {money(num(opts.get('roi_prep_cost')) or 0)} envio/prep</div>"
        )
    if not sweep:
        body.append(
            "<div class='info'>Todavia no hay barridos. Toca un boton <b>Barrer</b> para hacer el primero.</div>"
        )
        return page("deals", "".join(body), refresh=15 if running else None, refresh_url=rurl)

    errs = []
    for rid, rname in RETAILERS:
        r = sweep.get(rid)
        if not r:
            continue
        when = time.strftime("%d/%m %I:%M %p", time.localtime(r.get("t", 0)))
        flt = f" · filtro: {esc(r['filter'])}" if r.get("filter") else ""
        body.append(
            f"<div class='info'><span class='rt rt-{rid}'>{esc(rname)}</span> ultimo barrido <b>{esc(when)}</b> "
            f"({esc(r.get('reason', ''))}) · {len(r.get('items', []))} productos · "
            f"{r.get('used', 0)} busquedas · {r.get('cached', 0)} desde cache{flt}</div>"
        )
        errs += [f"{rname}: {e}" for e in (r.get("errors") or [])]

    body.append(f"<div class='info'><b>{len(shown)}</b> de {len(items)} productos cumplen tus filtros</div>")
    body += [f"<div class='err'>{esc(e)}</div>" for e in errs[:5]]
    if len(errs) > 5:
        body.append(f"<div class='err'>… y {len(errs) - 5} errores mas (ver Log de la app)</div>")
    body.append("<div class='grid'>" + "".join(card(it, amz, opts) for it in shown[:400]) + "</div>")
    if len(shown) > 400:
        body.append("<div class='info'>Se muestran los primeros 400. Ajusta los filtros para ver menos.</div>")
    return page("deals", "".join(body), refresh=15 if running else None, refresh_url=rurl)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("[hd-clearance] " + fmt % args)

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.rstrip("/").endswith("/health"):
            return self._send(200, "ok", "text/plain")
        qs = urllib.parse.parse_qs(parsed.query)
        form = {k: v[0] for k, v in qs.items()}
        form["end_list"] = qs.get("end", [])
        opts = load_options()
        view = form.get("view") or ("search" if form.get("q") else "deals")
        try:
            if view == "deals":
                notice = None
                rid = form.get("sweep")
                if rid == "1":
                    rid = "hd"
                if rid:
                    if rid not in RNAME:
                        notice = "Tienda de barrido no valida."
                    elif not opts.get("serpapi_key"):
                        notice = "Falta la API key de SerpApi en Configuration."
                    elif not sweep_targets(opts, rid):
                        notice = f"No hay tiendas de {RNAME[rid]} en Configuration."
                    elif start_sweep_thread(opts, "manual", rid):
                        time.sleep(1)
                        notice = f"Barrido de {RNAME[rid]} iniciado. Tarda unos minutos; puedes cerrar esta pagina."
                    else:
                        notice = "Ya hay un barrido en curso. Espera a que termine."
                if form.get("roi") == "1":
                    if not sp_configured(opts):
                        notice = "Faltan las credenciales de Amazon en Configuration."
                    else:
                        shown = finalize(collect_sweep_items(load_sweep()["r"]), read_filters(form), load_amz(), opts)
                        cands = roi_candidates(opts, shown, load_amz())
                        if not cands:
                            notice = "Todos los productos de este filtro ya tienen datos de Amazon de hoy."
                        elif start_roi_thread(opts, cands):
                            time.sleep(1)
                            notice = (f"Consultando Amazon para {len(cands)} productos. Tarda unos minutos "
                                      "(Amazon limita las consultas de precios).")
                        else:
                            notice = "Ya hay una consulta de Amazon en curso."
                return self._send(200, render_deals(opts, form, notice, parsed.query))
            if not form.get("q"):
                return self._send(200, render_search(opts, form))
            items, used, cached, errors = run_search(opts, form)
            f = read_filters(form)
            f["store"] = ""  # la tienda ya se aplico en la busqueda
            shown = finalize(items, f, load_amz(), opts)
            body = render_search(opts, form, results=(items, used, cached, errors, shown))
        except RuntimeError as e:
            body = render_search(opts, form, error=str(e))
        except Exception as e:  # noqa: BLE001
            print(f"[hd-clearance] error inesperado: {e!r}")
            body = page(view, f"<div class='err'>Error inesperado: {esc(e)}</div>")
        self._send(200, body)


def main():
    opts = load_options()
    print(
        f"[hd-clearance] v0.4 en puerto {PORT}; tiendas: {[s['key'] for s in store_list(opts)]}; "
        f"barrido auto: {sweep_retailers(opts)} a las {opts.get('sweep_hour')}h; TZ={os.environ.get('TZ', '?')}"
    )
    if not opts.get("serpapi_key"):
        print("[hd-clearance] AVISO: falta serpapi_key en Configuration")
    print(f"[hd-clearance] Amazon SP-API: {'configurado' if sp_configured(opts) else 'sin credenciales'}")
    threading.Thread(target=scheduler_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
