import json
import re
import time
import csv
from pathlib import Path
from urllib.parse import quote

import requests
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

# ========= CONFIG =========

JSON_PATH = "products_local.json"          # ton export Odoo
OUT_DIR = Path("datasheets")               # dossier PDF
OUT_DIR.mkdir(exist_ok=True)

LOG_CSV = Path("datasheets_log.csv")       # log des résultats

SEARCH_BASE = "https://www.hikvision.com/en/search/?q="

# Limiter le nombre de produits pour tester (None = tous)
MAX_PRODUCTS = None     # ex: 50

# ========= UTILITAIRES PRODUITS =========

MODEL_REGEX = re.compile(
    r'\b(?:iDS|IDS|DS|CS)-[A-Za-z0-9/()-]+',
    re.IGNORECASE
)

def normalize_model(model: str) -> str:
    return model.replace(" ", "").upper()

def extract_model_from_text(text: str | None) -> str | None:
    if not text:
        return None
    m = MODEL_REGEX.search(text)
    if not m:
        return None
    return normalize_model(m.group(0))

def detect_model(p: dict) -> str | None:
    """On essaie plusieurs champs dans un ordre logique."""
    for key in ("default_code", "barcode", "name", "search_tags"):
        val = p.get(key)
        model = extract_model_from_text(val)
        if model:
            return model
    return None

def sanitize_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name)

# ========= SELENIUM / HIKVISION =========

def create_driver(headless: bool = True):
    opts = Options()
    if headless:
        opts.add_argument("--headless=new")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("--ignore-certificate-errors")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")

    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(30)
    return driver

KEYWORDS = [
    "datasheet",
    "data sheet",
    "specification",
    "specifications",
    "fiche technique",
    "hoja de datos",
    "data sheet",
]

def text_matches_keywords(text: str) -> bool:
    t = (text or "").lower()
    return any(k in t for k in KEYWORDS)

def find_pdf_for_model_on_hikvision(driver, model: str) -> str | None:
    """
    Ouvre la page /search/?q=model et essaie de trouver un lien PDF pertinent.
    """
    url = SEARCH_BASE + quote(model)
    print(f"    → URL Hikvision : {url}")

    try:
        driver.get(url)
    except Exception as e:
        print("    ❌ Erreur chargement page :", e)
        return None

    # laisse le JS charger les résultats
    time.sleep(4)

    try:
        WebDriverWait(driver, 10).until(
            EC.presence_of_all_elements_located((By.TAG_NAME, "a"))
        )
    except Exception:
        print("    ⚠ Aucun lien <a> détecté (résultats vides ou page différente).")
        return None

    links = driver.find_elements(By.CSS_SELECTOR, "a[href*='.pdf']")
    if not links:
        print("    ⚠ Aucun lien .pdf trouvé sur la page.")
        return None

    candidate = None

    # 1) D'abord, liens dont le texte contient un mot-clé
    for a in links:
        href = a.get_attribute("href") or ""
        text = a.text or ""
        if not href.lower().endswith(".pdf"):
            continue
        if text_matches_keywords(text):
            candidate = href
            break

    # 2) Sinon, on prend le premier lien .pdf
    if not candidate:
        for a in links:
            href = a.get_attribute("href") or ""
            if href.lower().endswith(".pdf"):
                candidate = href
                break

    if candidate:
        return candidate
    else:
        print("    ⚠ Aucun PDF sélectionnable (liens sans href .pdf).")
        return None

# ========= TÉLÉCHARGEMENT =========

def download_pdf(url: str, model: str, session: requests.Session) -> str | None:
    filename = sanitize_filename(model) + ".pdf"
    dest = OUT_DIR / filename

    if dest.exists() and dest.stat().st_size > 0:
        # déjà téléchargé
        return str(dest)

    try:
        resp = session.get(url, timeout=60, stream=True)
    except Exception as e:
        print("    ❌ Erreur téléchargement :", e)
        return None

    if resp.status_code != 200:
        print("    ❌ HTTP", resp.status_code, "pour", url)
        return None

    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "pdf" not in ctype and not url.lower().endswith(".pdf"):
        print("    ⚠ Contenu non PDF (Content-Type =", ctype, ")")
        return None

    with open(dest, "wb") as f:
        for chunk in resp.iter_content(8192):
            if chunk:
                f.write(chunk)

    return str(dest)

# ========= LOG =========

def init_log():
    if not LOG_CSV.exists():
        with LOG_CSV.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["product_id", "name", "model", "status", "pdf_url", "pdf_path", "message"])

def append_log(prod_id, name, model, status, pdf_url, pdf_path, message):
    with LOG_CSV.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([prod_id, name, model or "", status, pdf_url or "", pdf_path or "", message])

# ========= MAIN =========

def main():
    with open(JSON_PATH, "r", encoding="utf-8") as f:
        products = json.load(f)

    print(f"{len(products)} produits chargés")

    init_log()
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/124.0 Safari/537.36"
    })

    driver = create_driver(headless=True)

    try:
        if MAX_PRODUCTS is not None:
            products_to_process = products[:MAX_PRODUCTS]
        else:
            products_to_process = products

        total = len(products_to_process)

        for idx, p in enumerate(products_to_process, start=1):
            name = p.get("name", "")
            prod_id = p.get("id") or p.get("odoo_id") or ""
            print(f"\n[{idx}/{total}] Produit : {name}")

            model = detect_model(p)
            if not model:
                msg = "Aucun code modèle DS/IDS/CS détecté."
                print("  →", msg)
                append_log(prod_id, name, None, "NO_MODEL", None, None, msg)
                continue

            print(f"  → Modèle détecté : {model}")

            pdf_url = find_pdf_for_model_on_hikvision(driver, model)
            if not pdf_url:
                msg = "Aucun PDF trouvé sur la page Hikvision."
                print("  ⚠", msg)
                append_log(prod_id, name, model, "NO_PDF", None, None, msg)
                continue

            print("  → PDF trouvé :", pdf_url)

            pdf_path = download_pdf(pdf_url, model, session)
            if not pdf_path:
                msg = "Échec du téléchargement du PDF."
                print("  ⚠", msg)
                append_log(prod_id, name, model, "DL_FAIL", pdf_url, None, msg)
                continue

            print("  ✅ PDF téléchargé :", pdf_path)
            append_log(prod_id, name, model, "OK", pdf_url, pdf_path, "OK")

            # petite pause "polie"
            time.sleep(1.0)

    finally:
        driver.quit()

    print("\nTerminé.")
    print("→ PDFs :", OUT_DIR)
    print("→ Log  :", LOG_CSV)

if __name__ == "__main__":
    main()
