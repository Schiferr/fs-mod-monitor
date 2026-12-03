#!/usr/bin/env python3
"""
Monitor de novos mods FS22 do KingMods -> canais do Discord.

Roda uma vez e termina (feito para o GitHub Actions a cada 15 min):
  1. Lê config.json e posted_mods.json
  2. Raspa as páginas de "novos mods" e "packs" do FS22 no KingMods
  3. Para cada mod ainda não postado: abre a página, extrai os dados,
     verifica o download, escolhe o canal e envia um embed via API REST
  4. Salva posted_mods.json (o workflow faz commit/push depois)

Variável de ambiente obrigatória: DISCORD_BOT_TOKEN
Variável opcional: DRY_RUN=1  -> não envia nada ao Discord, só imprime no log.
"""

from __future__ import annotations

import io
import json
import os
import random
import re
import sys
import time
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import cloudscraper
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"
STATE_FILE = ROOT / "posted_mods.json"

DISCORD_API = "https://discord.com/api/v10"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,pt-BR;q=0.8",
    "Referer": "https://www.kingmods.net/",
}
TIMEOUT = 30
DRY_RUN = os.environ.get("DRY_RUN", "").strip() in {"1", "true", "yes"}


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# Config e estado
# --------------------------------------------------------------------------- #
def load_config() -> dict:
    with CONFIG_FILE.open(encoding="utf-8") as f:
        return json.load(f)


def load_state() -> dict:
    """posted_mods.json -> {"posted": [ids...], "last_alert": epoch}"""
    if not STATE_FILE.exists():
        return {"posted": [], "last_alert": 0}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError:
        log("posted_mods.json corrompido — recomeçando do zero.")
        return {"posted": [], "last_alert": 0}
    if isinstance(data, list):  # compatibilidade com formato antigo (lista pura)
        data = {"posted": data}
    data.setdefault("posted", [])
    data.setdefault("last_alert", 0)
    data.setdefault("last_post", 0)       # epoch do último mod postado
    data.setdefault("last_heartbeat", 0)  # epoch do último aviso "sem mods novos"
    return data


def _state_core(state: dict) -> str:
    return json.dumps({k: v for k, v in state.items() if k != "updated_at"}, sort_keys=True)


def save_state(state: dict, limit: int) -> None:
    """Só regrava o arquivo se algo mudou — assim o Actions não faz commit a cada 15 min à toa."""
    state["posted"] = state["posted"][-limit:]
    if STATE_FILE.exists():
        try:
            old = json.loads(STATE_FILE.read_text(encoding="utf-8") or "{}")
            if isinstance(old, dict) and _state_core(old) == _state_core(state):
                log("Histórico sem mudanças — nada a salvar.")
                return
        except json.JSONDecodeError:
            pass
    state["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def make_session() -> requests.Session:
    s = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "desktop": True})
    s.headers.update(BROWSER_HEADERS)
    return s


def get_html(session: requests.Session, url: str) -> BeautifulSoup:
    for attempt in range(3):
        try:
            r = session.get(url, timeout=TIMEOUT)
            if r.status_code == 200:
                return BeautifulSoup(r.text, "html.parser")
            log(f"HTTP {r.status_code} em {url} (tentativa {attempt + 1})")
        except requests.RequestException as e:
            log(f"Erro de rede em {url}: {e} (tentativa {attempt + 1})")
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Não foi possível carregar {url}")


# --------------------------------------------------------------------------- #
# Raspagem
# --------------------------------------------------------------------------- #
@dataclass
class Mod:
    mod_id: str
    url: str
    from_packs: bool = False
    title: str = ""
    image: str | None = None
    categories: list[str] = field(default_factory=list)
    category_slugs: list[str] = field(default_factory=list)
    author: str | None = None
    brand: str | None = None
    version: str | None = None
    download_url: str | None = None


def list_mods(session, cfg: dict) -> list[Mod]:
    """Coleta os links de mods das páginas monitoradas (mais novos primeiro)."""
    pattern = re.compile(cfg["kingmods"]["padrao_link_mod"])
    base = cfg["kingmods"]["base_url"]
    found: dict[str, Mod] = {}
    for page in cfg["kingmods"]["paginas_monitoradas"]:
        soup = get_html(session, page["url"])
        count = 0
        for a in soup.find_all("a", href=True):
            # Ignora menus/rodapé/barra lateral (ex.: "Trending", "King's Choice") para não pegar mods antigos
            if a.find_parent(["nav", "header", "footer", "aside"]):
                continue
            href = a["href"].split("#")[0]
            m = pattern.search(href)
            if not m or "/download" in href:
                continue
            mod_id = m.group(1)
            if mod_id in found:
                continue
            found[mod_id] = Mod(mod_id=mod_id, url=urljoin(base, href),
                                from_packs=bool(page.get("eh_pack")) or "/packs/" in href)
            count += 1
        log(f"{count} mods encontrados em {page['url']}")
    return list(found.values())


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


CAT_RE = re.compile(r"/fs22/(?:categories|categorias|kategorien|kategorii|categorie)/[^?#]+")


def _add_cat(mod: Mod, name: str, href: str) -> None:
    name = _clean(name)
    name = re.sub(r"^[\d\s.,]+mods?\s+", "", name, flags=re.I)  # tira o contador "1 348 mods"
    path = urlparse(href).path.rstrip("/")
    if name and CAT_RE.search(path) and path not in mod.category_slugs:
        mod.categories.append(name)
        mod.category_slugs.append(path)


def _extract_categories(soup: BeautifulSoup, mod: Mod) -> None:
    # 1) Dados estruturados (mais estáveis que o layout)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for obj in items:
            if isinstance(obj, dict) and obj.get("@type") == "BreadcrumbList":
                for el in obj.get("itemListElement", []):
                    item = el.get("item")
                    href = item.get("@id", "") if isinstance(item, dict) else (item or "")
                    name = el.get("name") or (item.get("name") if isinstance(item, dict) else "")
                    _add_cat(mod, name or "", href)
    if mod.categories:
        return

    # 2) Breadcrumb HTML
    crumb = soup.find(attrs={"aria-label": re.compile("breadcrumb", re.I)}) or \
        soup.find(class_=re.compile("breadcrumb", re.I))
    if crumb:
        for a in crumb.find_all("a", href=CAT_RE):
            _add_cat(mod, a.get_text(), a["href"])
    if mod.categories:
        return

    # 3) Link de categoria dentro do conteúdo (fora do menu global). Prefere subcategoria
    #    (/categories/harvesters/cutters), cujo caminho já inclui a categoria-mãe.
    links = [a for a in soup.find_all("a", href=CAT_RE) if not a.find_parent(["nav", "header", "footer", "aside"])]
    links.sort(key=lambda a: -urlparse(a["href"]).path.rstrip("/").count("/"))
    for a in links[:1]:
        _add_cat(mod, a.get_text(), a["href"])


def parse_mod_page(session, mod: Mod, base_url: str) -> Mod:
    soup = get_html(session, mod.url)

    # Título
    og_title = soup.find("meta", property="og:title")
    h1 = soup.find("h1")
    mod.title = _clean(h1.get_text() if h1 else (og_title or {}).get("content", "")) or f"Mod #{mod.mod_id}"
    mod.title = re.sub(r"\s*[-|]\s*KingMods.*$", "", mod.title, flags=re.I)

    # Imagem de capa
    og_img = soup.find("meta", property="og:image")
    if og_img and og_img.get("content"):
        mod.image = urljoin(base_url, og_img["content"])
    else:
        img = soup.select_one("main img[src*='mods'], .swiper img, img[src*='/mods/']")
        if img:
            mod.image = urljoin(base_url, img.get("data-src") or img["src"])

    # Categorias — prioridade: JSON-LD BreadcrumbList > breadcrumb HTML > link de subcategoria no conteúdo
    _extract_categories(soup, mod)

    # Marca
    brand_a = next((a for a in soup.find_all("a", href=re.compile(r"/fs22/(brands|marcas|marken)/"))
                    if not a.find_parent(["nav", "header", "footer"])), None)
    if brand_a:
        mod.brand = re.sub(r"^[\d\s.,]+mods?\s+", "", _clean(brand_a.get_text()), flags=re.I) or None

    # Autor ("Published by X" / link de perfil)
    prof = next((a for a in soup.find_all("a", href=re.compile(r"/(en|pt|es|de|fr)/profile/"))
                 if not a.find_parent(["nav", "header", "footer"]) and _clean(a.get_text())), None)
    if prof:
        mod.author = _clean(prof.get_text())
    else:
        m = re.search(r"Published by\s+([^\n]+)", soup.get_text("\n"))
        if m:
            mod.author = _clean(m.group(1))[:80]

    # Versão
    m = re.search(r"\bV\s?(\d+(?:\.\d+){1,3})\b", soup.get_text(" "))
    if m:
        mod.version = m.group(1)

    # Link de download
    dl = None
    for a in soup.find_all("a", href=True):
        href, txt = a["href"], _clean(a.get_text()).lower()
        if "/download" in href or txt.startswith("download") or "baixar" in txt:
            dl = urljoin(base_url, href)
            break
    mod.download_url = dl
    return mod


# --------------------------------------------------------------------------- #
# Roteamento
# --------------------------------------------------------------------------- #
def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[-_/&>|,]+", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def keyword_hits(keyword: str, haystack: str) -> bool:
    kw = re.escape(normalize(keyword)).replace(r"\ ", r"\s+")
    return re.search(rf"\b{kw}(e?s)?\b", haystack) is not None


def route(mod: Mod, cfg: dict) -> str:
    """Retorna o NOME interno do canal (ex.: 'tratores').

    Testa primeiro só a subcategoria (a mais específica) e depois o caminho completo,
    assim "Maps & Buildings › Buildings" vai para fábricas e não para mapas.
    """
    full = normalize(" ".join(mod.categories + mod.category_slugs))
    if mod.from_packs or keyword_hits("pack", full):
        return cfg["canal_packs"]
    child = ""
    if mod.categories:
        last_slug = mod.category_slugs[-1].rsplit("/", 1)[-1] if mod.category_slugs else ""
        child = normalize(f"{mod.categories[-1]} {last_slug}")
    for haystack in filter(None, (child, full)):
        for rule in cfg["roteamento"]:
            if any(keyword_hits(k, haystack) for k in rule["palavras_chave"]):
                return rule["canal"]
    return cfg["canal_padrao"]


def channel_id(name: str, cfg: dict) -> str | None:
    cid = str(cfg["canais"].get(name, "")).strip()
    return cid if cid.isdigit() else None


# --------------------------------------------------------------------------- #
# Verificação do download
# --------------------------------------------------------------------------- #
@dataclass
class Check:
    ok: bool
    status: str           # texto exibido no card
    size_mb: float | None = None
    external: bool = False
    final_url: str | None = None


def verify_download(session, url: str | None, cfg: dict) -> Check:
    if not url:
        return Check(False, "❔ Link de download não encontrado na página")

    ext_hosts = [h.lower() for h in cfg.get("hosts_externos", [])]
    max_bytes = int(cfg["limites"]["tamanho_max_verificacao_mb"] * 1024 * 1024)

    def is_external(u: str) -> bool:
        host = urlparse(u).netloc.lower()
        return any(host == h or host.endswith("." + h) for h in ext_hosts)

    if is_external(url):
        return Check(True, "⚠️ Hospedagem externa — verifique o .zip antes de extrair", external=True, final_url=url)

    try:
        r = session.get(url, stream=True, allow_redirects=True, timeout=TIMEOUT)
    except requests.RequestException as e:
        return Check(False, f"❌ Download inacessível ({type(e).__name__})")

    with r:
        final = r.url
        if r.status_code != 200:
            return Check(False, f"❌ Download offline (HTTP {r.status_code})", final_url=final)
        if is_external(final):
            return Check(True, "⚠️ Hospedagem externa — verifique o .zip antes de extrair", external=True, final_url=final)

        ctype = r.headers.get("Content-Type", "").lower()
        cdisp = r.headers.get("Content-Disposition", "").lower()
        length = int(r.headers.get("Content-Length") or 0)
        size_mb = round(length / 1024 / 1024, 1) if length else None
        looks_zip = ("zip" in ctype or "octet-stream" in ctype or ".zip" in cdisp
                     or urlparse(final).path.lower().endswith(".zip"))

        if not looks_zip:
            # Página HTML intermediária (contador, captcha, etc.)
            if "text/html" in ctype:
                return Check(True, "⚠️ Página intermediária de download — verifique o .zip antes de extrair",
                             external=True, final_url=final)
            return Check(True, f"✅ Link online (tipo: {ctype or 'desconhecido'})", final_url=final)

        if length and length > max_bytes:
            return Check(True, f"✅ Link online — .zip grande demais para verificar automaticamente",
                         size_mb=size_mb, final_url=final)

        # Baixa (até o limite) e abre o zip procurando o modDesc.xml
        buf = io.BytesIO()
        for chunk in r.iter_content(256 * 1024):
            buf.write(chunk)
            if buf.tell() > max_bytes:
                return Check(True, "✅ Link online — .zip grande demais para verificar automaticamente",
                             size_mb=round(buf.tell() / 1024 / 1024, 1), final_url=final)
        size_mb = round(buf.tell() / 1024 / 1024, 1)

    try:
        with zipfile.ZipFile(buf) as z:
            bad = z.testzip()
            names = z.namelist()
    except zipfile.BadZipFile:
        return Check(False, "❌ Arquivo baixado não é um .zip válido", size_mb=size_mb, final_url=final)

    if bad:
        return Check(False, f"❌ .zip corrompido (falha em `{bad}`)", size_mb=size_mb, final_url=final)
    if any(n.lower().endswith("moddesc.xml") and n.count("/") == 0 for n in names):
        return Check(True, "✅ .zip íntegro com `modDesc.xml` (pronto para o FS22)", size_mb=size_mb, final_url=final)
    if any(n.lower().endswith(".zip") for n in names):
        return Check(True, "📦 .zip íntegro contendo outros .zip (provável pack — extraia antes de usar)",
                     size_mb=size_mb, final_url=final)
    if any(n.lower().endswith("moddesc.xml") for n in names):
        return Check(True, "⚠️ `modDesc.xml` está dentro de uma subpasta — reempacote antes de usar",
                     size_mb=size_mb, final_url=final)
    return Check(False, "❌ .zip sem `modDesc.xml` (não é um mod FS22 válido)", size_mb=size_mb, final_url=final)


# --------------------------------------------------------------------------- #
# Discord (API REST)
# --------------------------------------------------------------------------- #
def discord_post(token: str, cid: str, payload: dict) -> bool:
    if DRY_RUN:
        log(f"[DRY_RUN] canal {cid}: {json.dumps(payload, ensure_ascii=False)[:400]}")
        return True
    url = f"{DISCORD_API}/channels/{cid}/messages"
    headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json",
               "User-Agent": "FS22ModMonitor (https://github.com, 1.0)"}
    for attempt in range(4):
        r = requests.post(url, headers=headers, json=payload, timeout=TIMEOUT)
        if r.status_code in (200, 201):
            return True
        if r.status_code == 429:  # rate limit
            wait = float(r.json().get("retry_after", 2))
            log(f"Rate limit do Discord, aguardando {wait:.1f}s")
            time.sleep(wait + 0.5)
            continue
        if r.status_code in (401, 403):
            log(f"Discord recusou ({r.status_code}): token inválido ou bot sem permissão no canal {cid}. {r.text[:200]}")
            return False
        if r.status_code == 404:
            log(f"Canal {cid} não existe ou o bot não está no servidor. {r.text[:200]}")
            return False
        log(f"Erro Discord {r.status_code}: {r.text[:300]}")
        time.sleep(2 * (attempt + 1))
    return False


def build_embed(mod: Mod, channel_name: str, check: Check, cfg: dict) -> dict:
    vis = cfg["visual"]
    categoria = " › ".join(mod.categories) if mod.categories else "Não informada"
    fields = [
        {"name": "📂 Categoria", "value": categoria[:1024], "inline": True},
        {"name": "📢 Canal", "value": f"#{channel_name}", "inline": True},
    ]
    if mod.brand:
        fields.append({"name": "🏷️ Marca", "value": mod.brand[:1024], "inline": True})
    if mod.author:
        fields.append({"name": "👤 Autor", "value": mod.author[:1024], "inline": True})
    if mod.version:
        fields.append({"name": "🔢 Versão", "value": mod.version, "inline": True})
    if check.size_mb is not None:
        fields.append({"name": "💾 Tamanho", "value": f"{check.size_mb} MB", "inline": True})
    fields.append({"name": "🛡️ Verificação", "value": check.status[:1024], "inline": False})

    dl = mod.download_url or mod.url
    fields.append({"name": "⬇️ Download", "value": f"[Clique aqui para baixar]({dl})\n[Página do mod]({mod.url})",
                   "inline": False})

    embed = {
        "title": f"🚜 {mod.title}"[:256],
        "url": mod.url,
        "description": "Novo mod de **Farming Simulator 22** publicado no KingMods!",
        "color": vis["cor_embed"] if check.ok and not check.external else vis["cor_embed_aviso"],
        "fields": fields,
        "footer": {"text": vis["rodape"]},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if mod.image:
        embed["image"] = {"url": mod.image}
    return embed


def send_alert(token: str, cfg: dict, state: dict, error: str) -> None:
    cooldown = cfg["limites"]["intervalo_alerta_horas"] * 3600
    if time.time() - state.get("last_alert", 0) < cooldown:
        log("Alerta suprimido (cooldown ativo).")
        return
    cid = channel_id(cfg["canal_alertas"], cfg)
    if not cid:
        log("Canal de alertas sem ID configurado.")
        return
    run_url = ""
    if os.environ.get("GITHUB_RUN_ID"):
        run_url = (f"\n[Ver log da execução]({os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                   f"{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ['GITHUB_RUN_ID']})")
    payload = {"embeds": [{
        "title": "⚠️ Monitor FS22 — erro no scraper",
        "description": ("O monitor do KingMods falhou. Pode ser mudança no HTML do site, bloqueio "
                        "temporário ou instabilidade.\n```" + error[:1500] + "```" + run_url),
        "color": 15158332,
        "footer": {"text": "Próximo alerta só depois do intervalo configurado"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }]}
    if discord_post(token, cid, payload):
        state["last_alert"] = time.time()


# --------------------------------------------------------------------------- #
# Aviso para a staff quando não há mods novos
# --------------------------------------------------------------------------- #
AVISOS_SEM_MODS = [
    "Oi, pessoal! Dei uma passada no KingMods agora e não saiu nenhum mod novo de FS22 {periodo}, "
    "por isso não postei nada. Tá tudo rodando certinho — assim que aparecer algo eu mando. 👍",
    "Só pra vocês ficarem sabendo: nada de mod novo de FS22 no KingMods {periodo}. "
    "Sigo de olho e posto assim que publicarem alguma coisa. 🚜",
    "Tudo tranquilo por aqui! Conferi o KingMods e não teve mod novo de FS22 {periodo}, "
    "então nenhum post foi feito. Continuo verificando a cada 15 minutos. ✅",
    "Dia calmo no KingMods: nenhum mod novo de FS22 {periodo}. O monitor tá funcionando normal, "
    "é só que ninguém publicou nada mesmo. 😄",
]


def _periodo(desde: float) -> str:
    horas = (time.time() - desde) / 3600
    if horas < 1.5:
        return "na última hora"
    if horas < 36:
        return f"nas últimas {round(horas)} horas"
    return f"nos últimos {round(horas / 24)} dias"


def maybe_heartbeat(token: str, cfg: dict, state: dict) -> None:
    """Manda um aviso amigável no canal da staff se ficou muito tempo sem mod novo."""
    hb = cfg.get("aviso_staff") or {}
    if not hb.get("ativo"):
        return
    cid = str(hb.get("canal_id", "")).strip()
    if not cid.isdigit():
        log("Aviso para a staff ativo, mas 'aviso_staff.canal_id' não está configurado.")
        return
    now = time.time()
    if not state.get("last_post") and not state.get("last_heartbeat"):
        state["last_heartbeat"] = now  # 1ª vez com esta versão: começa a contar a partir de agora
        return
    ultimo = max(state.get("last_post", 0), state.get("last_heartbeat", 0))
    if now - ultimo < float(hb.get("intervalo_horas", 6)) * 3600:
        return
    desde = state.get("last_post") or state.get("last_heartbeat")
    texto = random.choice(AVISOS_SEM_MODS).format(periodo=_periodo(desde))
    if discord_post(token, cid, {"content": texto, "allowed_mentions": {"parse": []}}):
        state["last_heartbeat"] = now
        log("Aviso de 'sem mods novos' enviado para a staff.")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    cfg = load_config()
    state = load_state()
    limits = cfg["limites"]
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token and not DRY_RUN:
        log("ERRO: variável DISCORD_BOT_TOKEN não definida (configure em GitHub > Settings > Secrets).")
        return 1

    missing = [k for k in cfg["canais"] if not channel_id(k, cfg)]
    if missing:
        log(f"Aviso: canais sem ID configurado (serão redirecionados ao padrão): {', '.join(missing)}")

    session = make_session()
    posted = set(map(str, state["posted"]))
    first_run = not state["posted"]

    try:
        mods = list_mods(session, cfg)
        if not mods:
            raise RuntimeError("Nenhum mod encontrado nas páginas monitoradas — o HTML do site pode ter mudado.")
    except Exception as e:
        log(f"Falha crítica: {e}")
        send_alert(token, cfg, state, f"{type(e).__name__}: {e}")
        save_state(state, limits["max_registros_historico"])
        return 1

    new = [m for m in mods if m.mod_id not in posted]
    log(f"{len(new)} mod(s) novo(s) de {len(mods)} listados.")

    if first_run and limits.get("primeira_execucao_so_registrar", True):
        state["posted"].extend(m.mod_id for m in reversed(mods))
        save_state(state, limits["max_registros_historico"])
        log("Primeira execução: mods atuais registrados sem postar. Os próximos serão enviados normalmente.")
        return 0

    # Mais antigos primeiro, para a ordem no Discord ficar cronológica
    batch = list(reversed(new))[-limits["max_mods_por_execucao"]:]
    skipped = len(new) - len(batch)
    if skipped:
        log(f"{skipped} mod(s) acima do limite por execução foram marcados como vistos sem postar.")
        state["posted"].extend(m.mod_id for m in list(reversed(new))[:skipped])

    errors = 0
    sent = 0
    for mod in batch:
        try:
            parse_mod_page(session, mod, cfg["kingmods"]["base_url"])
            check = verify_download(session, mod.download_url, cfg)
            ch_name = route(mod, cfg)
            cid = channel_id(ch_name, cfg) or channel_id(cfg["canal_padrao"], cfg)
            if not cid:
                raise RuntimeError(f"Canal '{ch_name}' e canal padrão sem ID no config.json")
            log(f"→ {mod.title!r} | cat={mod.categories} | canal={ch_name} | {check.status}")
            if discord_post(token, cid, {"embeds": [build_embed(mod, ch_name, check, cfg)]}):
                state["posted"].append(mod.mod_id)
                sent += 1
            else:
                errors += 1
        except Exception as e:
            errors += 1
            log(f"Erro processando {mod.url}: {type(e).__name__}: {e}")
        time.sleep(limits["pausa_entre_mods_segundos"])

    if batch and errors == len(batch):
        send_alert(token, cfg, state, f"Todos os {errors} mods falharam nesta execução. Veja o log do Actions.")

    if sent:
        state["last_post"] = time.time()
    elif not batch:
        maybe_heartbeat(token, cfg, state)

    save_state(state, limits["max_registros_historico"])
    log(f"Concluído: {len(batch) - errors} enviado(s), {errors} erro(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
