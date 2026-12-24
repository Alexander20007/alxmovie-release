"""
Backend extrator de streams - Playerflix + Supabase
Suporta: WatchPlay, VIP Player
"""

import os
import re
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.parse
import requests
from flask import Flask, jsonify, request, Response, render_template
from flask_cors import CORS

# Carrega .env antes de importar o cliente, pois ele lê as variáveis
# de ambiente durante a inicialização do módulo.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from app import supabase_client as sb

app = Flask(__name__)
CORS(app)

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; TECNO KI5k) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/153.0.8010.36 Mobile Safari/537.36"
)

BASE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "pt-BR,pt;q=0.9",
}

CACHE_TTL = 15

NOMES_SERVIDORES = {
    "VIP Player": "ALX1",
    "Embed Play": "ALX2",
    "Premium": "ALX3",
    "WatchPlay": "ALX4",
    "Vidrift": "ALX5",
    "Vid Rift": "ALX5",
}

NOMES_REVERSOS = {v: k for k, v in NOMES_SERVIDORES.items()}
NOMES_REVERSOS["ALX5"] = "Vidrift"
# ALX2 e ALX3 são nomes públicos; internamente usam o mesmo embed Vidrift.
ALX_VIDRIFT_PROVIDER = {"ALX2": "orion", "ALX3": "bigbang"}
VIDRIFT_BASE = "https://embed.vidrift.net"

def http_get(url, extra_headers=None, timeout=15):
    headers = BASE_HEADERS.copy()
    if extra_headers:
        headers.update(extra_headers)
    r = requests.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r

def http_post(url, data=None, extra_headers=None, timeout=15):
    headers = BASE_HEADERS.copy()
    if extra_headers:
        headers.update(extra_headers)
    r = requests.post(url, headers=headers, data=data, timeout=timeout)
    r.raise_for_status()
    return r

def buscar_servidores(tipo, id_, season=None, episode=None):
    playerflix = sb.get_provider_url("playerflix")
    if tipo == "movie":
        path = f"filme/{id_}"
    else:
        path = f"serie/{id_}"
    season_param = season if season is not None else "null"
    episode_param = episode if episode is not None else "null"
    api_url = f"{playerflix}/inc/Ajax.php?type={tipo}&id={id_}&season={season_param}&episode={episode_param}"
    r = http_get(api_url, {
        "Referer": f"{playerflix}/{path}",
        "Origin": playerflix,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
    })
    data = r.json()
    if not data.get("status"):
        raise Exception("API playerflix retornou status=false")
    resultado = data["data"]

    # WatchPlay: garantir a rota correta para cada tipo de conteúdo.
    # Filmes usam /movie/; séries usam /tvshow/{id}/{season}/{episode}.
    options = resultado.setdefault("options", [])
    watchplay = next(
        (o for o in options if o.get("label") == "WatchPlay"),
        None
    )

    if tipo == "movie":
        watchplay_url = f"https://v2.watchplay.shop/movie/{id_}"
    else:
        watchplay_url = (
            f"https://v2.watchplay.shop/tvshow/{id_}/{season}/{episode}"
        )

    if watchplay:
        # O AJAX pode devolver /tv/..., mas a página com o player foi
        # confirmada em /tvshow/...
        watchplay["embed"] = watchplay_url
    else:
        options.append({
            "label": "WatchPlay",
            "budget": "manual",
            "embed": watchplay_url,
        })

    # Vidrift é mantido como uma única opção ALX5. Algumas respostas do
    # Playerflix já o anunciam com nomes diferentes (Vid Rift/ALX5).
    options[:] = [
        o for o in options
        if o.get("label") not in ("Vid Rift", "Vidrift", "ALX5")
    ]
    if tipo == "movie":
        vidrift_embed = f"{VIDRIFT_BASE}/embed/movie/{id_}?sub=pt"
    else:
        vidrift_embed = (
            f"{VIDRIFT_BASE}/embed/tv/{id_}/{season}/{episode}?sub=pt"
        )
    options.append({
        "label": "Vidrift",
        "budget": "manual",
        "embed": vidrift_embed,
    })

    return resultado

def _vidrift_lista(valor):
    if isinstance(valor, dict):
        return list(valor.values())
    if isinstance(valor, list):
        return valor
    return []


def _vidrift_expiracao(url):
    if not isinstance(url, str):
        return None
    m = re.search(r'[?&]expires=(\d+)', url)
    return int(m.group(1)) if m else None


def _extrair_vidrift_fontes(embed_url):
    """
    Extrai fontes independentes do Vidrift.
    BigBang: URL principal + fallback + legendas VTT.
    Orion: cada entrada orionStreams é uma fonte independente.
    Não assume que um provider pertence exclusivamente a filmes ou séries.
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": embed_url,
        "Origin": VIDRIFT_BASE,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    resposta = requests.get(embed_url, headers=headers, timeout=(8, 20))
    resposta.raise_for_status()

    match = re.search(r"(?:var|let|const)\s+embedMeta\s*=\s*", resposta.text)
    if not match:
        raise Exception("embedMeta não encontrado no HTML do Vidrift")

    trecho = resposta.text[match.end():].lstrip()
    meta, _ = json.JSONDecoder().raw_decode(trecho)
    fontes = []

    # BigBang: manter principal e fallback como fontes distintas.
    for campo, papel in (("bigbangUrl", "primary"), ("bigbangFallback", "fallback")):
        candidato = meta.get(campo)
        if isinstance(candidato, str) and candidato.strip():
            url = urllib.parse.urljoin(VIDRIFT_BASE + "/", candidato.strip())
            if not any(x["url"] == url for x in fontes):
                fontes.append({
                    "provider": "bigbang",
                    "papel": papel,
                    "nome": "BigBang" if papel == "primary" else "BigBang Fallback",
                    "url": url,
                    "expires_at": _vidrift_expiracao(url),
                })

    # Legendas VTT próprias do BigBang, quando publicadas no embedMeta.
    legendas_bigbang = []
    for item in _vidrift_lista(meta.get("bigbangSubtitles")):
        if not isinstance(item, dict):
            continue
        url = item.get("url") or item.get("src") or item.get("file")
        if isinstance(url, str) and url.strip():
            legendas_bigbang.append({
                "id": item.get("code"),
                "idioma": item.get("lang"),
                "nome": item.get("label") or item.get("lang"),
                "url": urllib.parse.urljoin(VIDRIFT_BASE + "/", url.strip()),
                "formato": "vtt",
            })

    # Orion: cada stream pode representar um idioma/fonte separado.
    streams = _vidrift_lista(meta.get("orionStreams"))
    for indice, stream in enumerate(streams):
        if isinstance(stream, str):
            candidato = stream
            nome = f"Orion {indice + 1}"
            idioma = None
            subtitle_list = None
        elif isinstance(stream, dict):
            candidato = next((
                stream.get(k) for k in
                ("url", "src", "file", "playlist", "master", "hls")
                if isinstance(stream.get(k), str) and stream.get(k)
            ), None)
            nome = stream.get("name") or stream.get("label") or f"Orion {indice + 1}"
            idioma = stream.get("lang") or stream.get("language")
            subtitle_list = stream.get("subtitleListUrl")
        else:
            continue

        if isinstance(candidato, str) and ".m3u8" in candidato.lower():
            url = urllib.parse.urljoin(VIDRIFT_BASE + "/", candidato)
            fontes.append({
                "provider": "orion",
                "papel": "stream",
                "indice": indice,
                "nome": nome,
                "idioma": idioma,
                "url": url,
                "expires_at": _vidrift_expiracao(url),
                "subtitle_list_url": (
                    urllib.parse.urljoin(VIDRIFT_BASE + "/", subtitle_list)
                    if isinstance(subtitle_list, str) and subtitle_list else None
                ),
            })

    # Anexa metadados auxiliares sem expor playbackToken.
    return {
        "fontes": fontes,
        "legendas_bigbang": legendas_bigbang,
        "tipo": meta.get("type"),
        "tmdb_id": meta.get("tmdbId"),
        "anilist": meta.get("anilist"),
        "ano": meta.get("year"),
        "codec_bigbang": meta.get("bigbangCodec"),
        "idioma_original": meta.get("lang"),
    }


def _extrair_vidrift(embed_url, provider=None, stream_index=None):
    """Extrai uma fonte Vidrift específica; auto preserva Orion como primeira opção."""
    dados = _extrair_vidrift_fontes(embed_url)
    fontes = dados["fontes"]
    preferido = (provider or "auto").strip().lower()

    if preferido in ("bigbang_fallback", "bigbang-fallback", "fallback"):
        candidatos = [f for f in fontes if f["provider"] == "bigbang" and f.get("papel") == "fallback"]
    elif preferido in ("bigbang", "bb"):
        candidatos = [f for f in fontes if f["provider"] == "bigbang" and f.get("papel") == "primary"]
    elif preferido in ("orion",):
        candidatos = [f for f in fontes if f["provider"] == "orion"]
        if stream_index is not None:
            try:
                indice = int(stream_index)
                candidatos = [candidatos[indice]] if 0 <= indice < len(candidatos) else []
            except (ValueError, TypeError, IndexError):
                candidatos = []
    else:
        candidatos = [f for f in fontes if f["provider"] == "orion"]
        if not candidatos:
            candidatos = [f for f in fontes if f["provider"] == "bigbang" and f.get("papel") == "primary"]
        if not candidatos:
            candidatos = [f for f in fontes if f["provider"] == "bigbang" and f.get("papel") == "fallback"]

    if candidatos:
        escolhido = candidatos[0]
        return escolhido["url"], escolhido.get("expires_at")

    raise Exception("O Vidrift não disponibilizou uma fonte HLS para o provider solicitado")

def extrair_m3u8(embed_url, provider=None, stream_index=None):
    if "embed.vidrift.net" in embed_url:
        return _extrair_vidrift(embed_url, provider=provider, stream_index=stream_index)

    playerflix = sb.get_provider_url("playerflix")
    if "embedplayer2.xyz" in embed_url or "embedplayer1.xyz" in embed_url:
        embed_id = embed_url.rstrip("/").split("/")[-1]
        base = embed_url.split("/video/")[0]
        api_url = f"{base}/player/index.php?data={embed_id}&do=getVideo"
        r = http_post(
            api_url,
            data=f"hash={embed_id}&r={base}/",
            extra_headers={
                "Referer": f"{base}/",
                "Origin": base,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        data = r.json()
        m3u8 = data.get("securedLink") or data.get("videoSource")
        expires_match = re.search(r'expires=(\d+)', m3u8)
        expires_at = int(expires_match.group(1)) if expires_match else None
        return m3u8, expires_at

    if "v1.watchplay.shop" in embed_url:
        embed_url = embed_url.replace("v1.watchplay.shop", "v2.watchplay.shop")
    referer_watchplay = "https://v2.watchplay.shop/"
    r = http_get(embed_url, {
        "Referer": referer_watchplay,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })
    match = re.search(r'url\s*:\s*["\']((?:\\.|[^"\\])*)["\']', r.text)
    if not match:
        raise Exception("M3U8 nao encontrado no HTML do embed")
    m3u8 = match.group(1).replace(r"\/", "/").replace(r"\u0026", "&")
    expires_match = re.search(r'expires=(\d+)', m3u8)
    expires_at = int(expires_match.group(1)) if expires_match else None
    return m3u8, expires_at

@app.route("/player")
def player_local():
    return render_template("player.html")


@app.route("/")
def home():
    return jsonify({
        "status": "online",
        "servico": "Extrator de Streams",
        "servidores_suportados": ["WatchPlay", "VIP Player", "Vidrift (BigBang e Orion)"],
        "endpoints": [
            "GET /api/stream/movie/<id>                 -> filme (auto)",
            "GET /api/stream/tv/<id>/<s>/<e>            -> serie (auto)",
            "GET /api/stream/anime/<anilist_id>/<episode> -> anime Vidrift",
            "GET /api/servers/anime/<anilist_id>/<episode> -> fontes anime Vidrift",
            "GET /api/stream/movie/<id>?servidor=ALX5&fonte=bigbang|orion",
            "GET /api/stream/tv/<id>/<s>/<e>?servidor=ALX5&fonte=bigbang|orion",
            "Para Orion com vários idiomas: acrescentar &indice=0,1,2...",
            "GET /api/servers/movie/<id>                -> lista servidores filme",
            "GET /api/servers/tv/<id>/<s>/<e>           -> lista servidores serie",
            "GET /api/servers/working/movie/<id>, /tv/<id>/<s>/<e> ou /anime/<anilist_id>/<ep> -> ALX1–ALX4",
            "GET /api/proxy?url=...                      -> proxy padrão (WatchPlay)",
            "GET /api/proxy/vip?url=...                  -> proxy exclusivo VIP Player",
            "GET /api/teste-bloqueio                     -> teste de bloqueio de IP",
        ]
    })

@app.route("/api/servers/movie/<id_>")
def servers_movie(id_):
    return _listar_servidores("movie", id_)

@app.route("/api/servers/tv/<id_>/<season>/<episode>")
def servers_tv(id_, season, episode):
    return _listar_servidores("tv", id_, season, episode)

def _listar_servidores(tipo, id_, season=None, episode=None):
    try:
        data = buscar_servidores(tipo, id_, season, episode)
        options = data.get("options", [])
        
        servidores_formatados = []
        for o in options:
            nome_original = o.get("label")
            novo_nome = NOMES_SERVIDORES.get(nome_original, nome_original)
            servidores_formatados.append({
                "label": novo_nome,
                "budget": o.get("budget"),
                "embed": o.get("embed"),
                "nome_original": nome_original
            })
            
        return jsonify({
            "status": True,
            "titulo": data.get("title"),
            "id": id_,
            "tipo": tipo,
            "temporada": season,
            "episodio": episode,
            "servidores": servidores_formatados,
        })
    except Exception as e:
        return jsonify({"erro": str(e)}), 500


def _nome_servidor_normalizado(nome_original):
    """Converte o nome do Playerflix para o identificador ALX."""
    if not nome_original:
        return None
    if nome_original in NOMES_SERVIDORES:
        return NOMES_SERVIDORES[nome_original]
    if nome_original in NOMES_REVERSOS:
        return nome_original
    return nome_original




def _headers_validacao_m3u8(nome_servidor, embed_url):
    """
    Reutiliza a identidade HTTP esperada por cada origem.
    A validação consulta apenas a playlist M3U8; não descarrega segmentos.
    """
    headers = BASE_HEADERS.copy()
    headers.update({
        "Accept": "application/vnd.apple.mpegurl, application/x-mpegURL, */*",
        "Connection": "close",
    })

    if nome_servidor == "ALX4":
        headers.update({
            "Referer": "https://v2.watchplay.shop/",
            "Origin": "https://v2.watchplay.shop",
        })
    elif nome_servidor in ("ALX2", "ALX3", "ALX5"):
        headers.update({
            "Referer": embed_url,
            "Origin": "https://embed.vidrift.net",
        })
    elif nome_servidor == "ALX1":
        parsed_embed = urllib.parse.urlparse(embed_url)
        if parsed_embed.scheme and parsed_embed.netloc:
            origem = f"{parsed_embed.scheme}://{parsed_embed.netloc}"
            headers.update({
                "Referer": embed_url,
                "Origin": origem,
            })

    return headers


def validar_m3u8_leve(m3u8_url, nome_servidor, embed_url):
    """Valida apenas o cabeçalho da playlist, sem descarregar segmentos."""
    resposta = None
    try:
        resposta = requests.get(
            m3u8_url,
            headers=_headers_validacao_m3u8(nome_servidor, embed_url),
            timeout=(5, 8), stream=True, allow_redirects=True,
        )
        codigo = resposta.status_code
        if codigo in (401, 403):
            return {
                "status": "bloqueio_api", "http_code": codigo,
                "motivo": "A origem recusou o IP/ambiente da API. O link foi extraído, mas precisa de teste no ExoPlayer.",
            }
        if codigo in (404, 410):
            return {"status": "indisponivel", "http_code": codigo,
                    "motivo": "Playlist não encontrada ou expirada."}
        if codigo < 200 or codigo >= 300:
            return {"status": "erro_http", "http_code": codigo,
                    "motivo": "Resposta HTTP não esperada."}
        prefixo = next(resposta.iter_content(chunk_size=4096), b"")
        texto = prefixo.decode("utf-8", errors="replace").lstrip("\ufeff \r\n\t")
        if "#EXTM3U" not in texto[:1024]:
            return {"status": "resposta_invalida", "http_code": codigo,
                    "motivo": "A resposta não contém o cabeçalho de uma playlist M3U8."}
        return {"status": "ok", "http_code": codigo,
                "motivo": "Playlist M3U8 acessível e identificada."}
    except requests.Timeout:
        return {"status": "inconclusivo", "http_code": None,
                "motivo": "Tempo limite da validação excedido."}
    except requests.RequestException as erro:
        return {"status": "inconclusivo", "http_code": None,
                "motivo": f"Falha de rede: {str(erro)[:180]}"}
    except Exception as erro:
        return {"status": "inconclusivo", "http_code": None,
                "motivo": f"Falha na validação: {str(erro)[:180]}"}
    finally:
        if resposta is not None:
            resposta.close()


def _url_m3u8_valida(url):
    if not isinstance(url, str):
        return False
    parsed = urllib.parse.urlparse(url)
    return (parsed.scheme in ("http", "https") and bool(parsed.netloc)
            and ".m3u8" in parsed.path.lower())


def _validar_item_working(nome, m3u8, expires_at, embed):
    """Monta um item apenas quando o link foi extraído e não está expirado."""
    if not _url_m3u8_valida(m3u8):
        return None
    agora = int(time.time())
    if isinstance(expires_at, (int, float)) and int(expires_at) <= agora:
        return None
    validacao = validar_m3u8_leve(m3u8, nome, embed)
    estado = validacao.get("status")
    if estado not in ("ok", "bloqueio_api"):
        # Timeout, 404, 410 e resposta inválida não são anunciados como servidores disponíveis.
        return None
    bloqueado = estado == "bloqueio_api"
    return {
        "label": nome, "servidor": nome,
        "status": "BLOQUEIO_API" if bloqueado else "VALIDO",
        "m3u8": m3u8, "m3u8_extraido": True,
        "expires_at": expires_at,
        "validacao_m3u8": validacao,
        "validacao_cliente": "PENDENTE" if bloqueado else "NAO_NECESSARIA",
        "requer_teste_exoplayer": bloqueado,
    }


def _testar_servidor_working(nome, candidatos):
    """Executa um servidor isoladamente; chamado em paralelo para ALX1–ALX4."""
    for candidato in candidatos:
        embed = candidato.get("embed") or ""
        try:
            if nome in ALX_VIDRIFT_PROVIDER:
                dados = _extrair_vidrift_fontes(embed)
                provider = ALX_VIDRIFT_PROVIDER[nome]
                fontes = [f for f in dados["fontes"] if f.get("provider") == provider]
                if provider == "orion":
                    fontes.sort(key=lambda f: f.get("indice", 0))
                else:
                    # BigBang: testar primeiro a fonte principal e depois o fallback.
                    fontes.sort(key=lambda f: 0 if f.get("papel") == "primary" else 1)
                for fonte in fontes:
                    item = _validar_item_working(nome, fonte.get("url"), fonte.get("expires_at"), embed)
                    if item:
                        item.update({
                            "provider_vidrift": provider,
                            "fonte_nome": fonte.get("nome"),
                            "idioma": fonte.get("idioma"),
                            "papel": fonte.get("papel"),
                        })
                        if provider == "bigbang":
                            item["legendas_bigbang"] = dados.get("legendas_bigbang", [])
                            item["codec_bigbang"] = dados.get("codec_bigbang")
                        else:
                            item["indice"] = fonte.get("indice")
                            item["subtitle_list_url"] = fonte.get("subtitle_list_url")
                        return item
                return None

            m3u8, expires_at = extrair_m3u8(embed)
            return _validar_item_working(nome, m3u8, expires_at, embed)
        except Exception as erro:
            print(f"[WORKING] {nome}: {str(erro)[:220]}")
    return None


def _listar_servidores_funcionais(tipo, id_, season=None, episode=None):
    """Lista ALX1–ALX4; executa os quatro testes em paralelo."""
    cache_key = (
        f"working:v4:{tipo}:{id_}:"
        f"{season if season is not None else 'null'}:"
        f"{episode if episode is not None else 'null'}"
    )
    try:
        try:
            cached = sb.cache_get(cache_key)
        except Exception as cache_err:
            print(f"[WORKING] Falha ao consultar cache: {cache_err}")
            cached = None
        if cached:
            cached["cache"] = True
            return jsonify(cached)

        data = buscar_servidores(tipo, id_, season, episode)
        options = data.get("options", [])
        grupos = {nome: [] for nome in ("ALX1", "ALX2", "ALX3", "ALX4")}
        embed_vidrift = None
        for option in options:
            nome = _nome_servidor_normalizado(option.get("label"))
            embed = option.get("embed")
            if nome == "ALX5" and embed:
                embed_vidrift = embed
            elif nome in ("ALX1", "ALX4") and embed:
                grupos[nome].append(option)
        if embed_vidrift:
            grupos["ALX2"].append({"embed": embed_vidrift})
            grupos["ALX3"].append({"embed": embed_vidrift})

        funcionais = []
        # Cada servidor/provider é independente e pode terminar sem bloquear os outros.
        with ThreadPoolExecutor(max_workers=4) as executor:
            futuros = {
                executor.submit(_testar_servidor_working, nome, grupos[nome]): nome
                for nome in ("ALX1", "ALX2", "ALX3", "ALX4")
            }
            resultados = {}
            for futuro in as_completed(futuros):
                nome = futuros[futuro]
                try:
                    resultados[nome] = futuro.result()
                except Exception as erro:
                    print(f"[WORKING] {nome}: erro inesperado: {erro}")
                    resultados[nome] = None
        for nome in ("ALX1", "ALX2", "ALX3", "ALX4"):
            if resultados.get(nome):
                funcionais.append(resultados[nome])

        resultado = {
            "status": True, "titulo": data.get("title"), "id": id_, "tipo": tipo,
            "total": len(funcionais), "servidores": funcionais,
            "servidores_funcionais": funcionais, "cache": False,
            "legenda_status": {
                "VALIDO": "Playlist confirmada pelo servidor da API.",
                "BLOQUEIO_API": "Link extraído, mas a origem bloqueou o IP da API; validar no ExoPlayer.",
            },
        }
        if tipo == "tv":
            resultado["temporada"] = season
            resultado["episodio"] = episode

        agora = int(time.time())
        expiracoes = [int(x["expires_at"]) for x in funcionais
                      if isinstance(x.get("expires_at"), (int, float))]
        ttl_final = min(CACHE_TTL, min(expiracoes) - agora - 60) if expiracoes else CACHE_TTL
        if ttl_final > 0:
            try:
                sb.cache_set(cache_key, resultado, ttl_seconds=ttl_final)
            except Exception as cache_err:
                print(f"[WORKING] Falha ao guardar cache: {cache_err}")
        return jsonify(resultado)
    except Exception as erro:
        return jsonify({"status": False, "erro": str(erro), "id": id_, "tipo": tipo}), 500


@app.route("/api/servers/working", defaults={"path": ""})
@app.route("/api/servers/working/<path:path>")
def servers_working(path):
    """
    Rota-base única:
      /api/servers/working/movie/550
      /api/servers/working/tv/1429/1/1
    """
    partes = [parte for parte in path.split("/") if parte]

    if len(partes) == 2 and partes[0] == "movie":
        return _listar_servidores_funcionais("movie", partes[1])

    if len(partes) == 4 and partes[0] == "tv":
        return _listar_servidores_funcionais(
            "tv", partes[1], partes[2], partes[3]
        )

    if len(partes) == 3 and partes[0] == "anime":
        return _listar_servidores_funcionais_anime(partes[1], partes[2])

    return jsonify({
        "status": False,
        "erro": "Caminho inválido.",
        "exemplos": [
            "/api/servers/working/movie/550",
            "/api/servers/working/tv/1429/1/1",
            "/api/servers/working/anime/11061/1",
        ],
    }), 400


def _listar_servidores_funcionais_anime(anilist_id, episode):
    """Lista Orion/BigBang como ALX2/ALX3 para anime (AniList)."""
    cache_key = f"working:v2:anime:{anilist_id}:{episode}"
    try:
        cached = sb.cache_get(cache_key)
        if cached:
            cached["cache"] = True
            return jsonify(cached)
    except Exception:
        pass
    embed = f"{VIDRIFT_BASE}/embed/anilist/{anilist_id}/{episode}?sub=pt"
    grupos = {"ALX2": [{"embed": embed}], "ALX3": [{"embed": embed}]}
    itens = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        futuros = {executor.submit(_testar_servidor_working, nome, grupos[nome]): nome
                   for nome in ("ALX2", "ALX3")}
        resultados = {futuros[f]: f.result() for f in as_completed(futuros)}
    for nome in ("ALX2", "ALX3"):
        if resultados.get(nome):
            itens.append(resultados[nome])
    resultado = {"status": True, "tipo": "anime", "id": anilist_id,
                 "anilist_id": anilist_id, "episodio": int(episode),
                 "total": len(itens), "servidores": itens,
                 "servidores_funcionais": itens, "cache": False}
    try:
        sb.cache_set(cache_key, resultado, ttl_seconds=CACHE_TTL)
    except Exception:
        pass
    return jsonify(resultado)


@app.route("/api/stream/anime/<anilist_id>/<episode>")
def stream_anime(anilist_id, episode):
    return _extrair_stream_anime(anilist_id, episode)


@app.route("/api/servers/anime/<anilist_id>/<episode>")
def servers_anime(anilist_id, episode):
    try:
        embed = f"{VIDRIFT_BASE}/embed/anilist/{anilist_id}/{episode}?sub=pt"
        dados = _extrair_vidrift_fontes(embed)
        fontes = [
            {
                "provider": f["provider"],
                "papel": f.get("papel"),
                "indice": f.get("indice"),
                "nome": f.get("nome"),
                "idioma": f.get("idioma"),
                "m3u8": f["url"],
                "subtitle_list_url": f.get("subtitle_list_url"),
            }
            for f in dados["fontes"]
        ]
        return jsonify({
            "status": True,
            "tipo": "anime",
            "anilist_id": anilist_id,
            "episodio": int(episode),
            "servidores": [{"label": "ALX5", "provider": "Vidrift", "fontes": fontes}],
            "legendas_bigbang": dados["legendas_bigbang"],
        })
    except Exception as erro:
        return jsonify({"status": False, "erro": str(erro)}), 500


def _extrair_stream_anime(anilist_id, episode):
    """Rota Vidrift para anime: o identificador do embed é AniList, não TMDB."""
    try:
        embed = f"{VIDRIFT_BASE}/embed/anilist/{anilist_id}/{episode}?sub=pt"
        servidor_req = request.args.get("servidor")
        fonte = ALX_VIDRIFT_PROVIDER.get(servidor_req) or request.args.get("fonte") or request.args.get("provider") or "auto"
        indice = request.args.get("indice")
        m3u8, expires_at = _extrair_vidrift(embed, provider=fonte, stream_index=indice)
        dados = _extrair_vidrift_fontes(embed)
        fontes = [
            {
                "provider": f["provider"],
                "papel": f.get("papel"),
                "indice": f.get("indice"),
                "nome": f.get("nome"),
                "idioma": f.get("idioma"),
                "m3u8": f["url"],
                "expires_at": f.get("expires_at"),
                "subtitle_list_url": f.get("subtitle_list_url"),
            }
            for f in dados["fontes"]
        ]
        escolhido = next((f for f in fontes if f["m3u8"] == m3u8), None)
        resultado = {
            "status": True,
            "tipo": "anime",
            "id": anilist_id,
            "anilist_id": anilist_id,
            "episodio": int(episode),
            "servidor": servidor_req if servidor_req in ("ALX2", "ALX3") else "ALX5",
            "provider_vidrift": escolhido.get("provider") if escolhido else fonte,
            "embed": embed,
            "m3u8": m3u8,
            "expires_at": expires_at,
            "fontes_vidrift": fontes,
            "m3u8_fallback": next((f["url"] for f in dados["fontes"] if f.get("provider") == "bigbang" and f.get("papel") == "fallback"), None),
            "legendas_bigbang": dados["legendas_bigbang"],
            "codec_bigbang": dados.get("codec_bigbang"),
        }
        return jsonify(resultado)
    except Exception as erro:
        return jsonify({
            "status": False,
            "tipo": "anime",
            "id": anilist_id,
            "episodio": episode,
            "erro": str(erro),
        }), 500


@app.route("/api/stream/movie/<id_>")
def stream_movie(id_):
    return _extrair_stream("movie", id_)

@app.route("/api/stream/tv/<id_>/<season>/<episode>")
def stream_tv(id_, season, episode):
    return _extrair_stream("tv", id_, season, episode)

def _extrair_stream(tipo, id_, season=None, episode=None):
    try:
        servidor_requisitado = request.args.get("servidor")
        servidor_escolhido = servidor_requisitado
        fonte_vidrift = request.args.get("fonte") or request.args.get("provider")
        indice_vidrift = request.args.get("indice")
        provider_publico = ALX_VIDRIFT_PROVIDER.get(servidor_requisitado)
        servidor_publico = servidor_requisitado
        if provider_publico:
            fonte_vidrift = provider_publico
            servidor_escolhido = "Vidrift"
        elif servidor_escolhido in NOMES_REVERSOS:
            servidor_escolhido = NOMES_REVERSOS[servidor_escolhido]

        cache_key = (
            f"stream:v7:{tipo}:{id_}:{season}:{episode}:"
            f"{servidor_escolhido or 'auto'}:{fonte_vidrift or 'auto'}:{indice_vidrift or '0'}"
        )

        cached = sb.cache_get(cache_key)
        if cached:
            cached["cache"] = True
            return jsonify(cached)

        data = buscar_servidores(tipo, id_, season, episode)
        options = data.get("options", [])
        if not options:
            return jsonify({"erro": "Nenhum servidor disponivel"}), 404

        candidatos = []

        if servidor_escolhido:
            escolhido = next(
                (o for o in options if o.get("label") == servidor_escolhido),
                None
            )
            if not escolhido:
                return jsonify({
                    "erro": f"Servidor '{servidor_escolhido}' nao encontrado",
                    "disponiveis": [o.get("label") for o in options],
                }), 404
            # Escolha explicita: nunca recorrer a outro servidor.
            candidatos = [escolhido]
        else:
            candidatos = [o for o in options if o.get("budget") == "success"]
            if not candidatos:
                candidatos = options

        escolhido = None
        m3u8 = None
        expires_at = None
        ultimo_erro = None
        tentados = []

        for cand in candidatos:
            label_original = cand.get("label")
            tentados.append(NOMES_SERVIDORES.get(label_original, label_original))
            try:
                m3u8, expires_at = extrair_m3u8(
                    cand["embed"],
                    provider=fonte_vidrift if _nome_servidor_normalizado(cand.get("label")) == "ALX5" else None,
                    stream_index=indice_vidrift if _nome_servidor_normalizado(cand.get("label")) == "ALX5" else None
                )
                escolhido = cand
                break
            except Exception as e:
                ultimo_erro = str(e)
                print(f"[WARN] Falha ao extrair de {label_original}: {e}")
                continue

        if not escolhido or not m3u8:
            return jsonify({
                "erro": "Nao foi possivel extrair M3U8 de nenhum servidor",
                "ultimo_erro": ultimo_erro,
                "servidores_tentados": tentados,
            }), 500

        nome_escolhido = servidor_publico if provider_publico else NOMES_SERVIDORES.get(escolhido.get("label"), escolhido.get("label"))

        resultado = {
            "status": True,
            "titulo": data.get("title"),
            "id": id_,
            "tipo": tipo,
            "servidor": nome_escolhido,
            "embed": escolhido.get("embed"),
            "m3u8": m3u8,
            "expires_at": expires_at,
            "servidores_disponiveis": [
                {"label": NOMES_SERVIDORES.get(o.get("label"), o.get("label")), "budget": o.get("budget")}
                for o in options
            ],
            "servidores_tentados": tentados,
        }

        # Expõe as duas famílias de fontes ALX5 sem alterar o contrato
        # principal: m3u8 continua a ser a fonte selecionada acima.
        if nome_escolhido in ("ALX2", "ALX3", "ALX5"):
            try:
                inventario = _extrair_vidrift_fontes(escolhido.get("embed", ""))
                resultado["provider_vidrift"] = (
                    fonte_vidrift or
                    ("orion" if any(f["provider"] == "orion" for f in inventario["fontes"]) else "bigbang")
                )
                resultado["fontes_vidrift"] = [
                    {
                        "provider": f["provider"],
                        "papel": f.get("papel"),
                        "indice": f.get("indice"),
                        "nome": f.get("nome"),
                        "idioma": f.get("idioma"),
                        "m3u8": f["url"],
                        "expires_at": f.get("expires_at"),
                        "subtitle_list_url": f.get("subtitle_list_url"),
                    }
                    for f in inventario["fontes"]
                ]
                resultado["legendas_bigbang"] = inventario["legendas_bigbang"]
                resultado["codec_bigbang"] = inventario.get("codec_bigbang")
                resultado["m3u8_fallback"] = next((
                    f["url"] for f in inventario["fontes"]
                    if f.get("provider") == "bigbang" and f.get("papel") == "fallback"
                ), None)
            except Exception as meta_err:
                resultado["aviso_fontes_vidrift"] = str(meta_err)

        if tipo == "tv":
            resultado["temporada"] = season
            resultado["episodio"] = episode
            ne = data.get("next_episode")
            if ne:
                resultado["proximo_episodio"] = {
                    "season": ne.get("season_number"),
                    "episode": ne.get("episode_number"),
                    "title": ne.get("title"),
                }

        ttl_final = CACHE_TTL
        if expires_at:
            segundos_restantes = expires_at - int(time.time())
            ttl_final = max(5, min(CACHE_TTL, segundos_restantes - 60))

        try:
            sb.cache_set(cache_key, resultado, ttl_seconds=ttl_final)
        except Exception as cache_err:
            print(f"[WARN] Falha ao salvar cache: {cache_err}")

        return jsonify(resultado)

    except Exception as e:
        return jsonify({"erro": str(e), "tipo": tipo, "id": id_}), 500

      

@app.route("/api/proxy")
def proxy():
    url = request.args.get("url")
    referer = request.args.get("referer", "https://v2.watchplay.shop/")
    if not url:
        return "Faltando parametro ?url=", 400

    try:
        extra_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://v2.watchplay.shop/",
            "Origin": "https://v2.watchplay.shop",
            "Accept": "*/*",
            "Accept-Language": "pt-BR,pt;q=0.9",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "cross-site",
        }

        r = http_get(url, extra_headers, timeout=20)
        content_type = r.headers.get("Content-Type", "application/octet-stream")
        is_m3u8 = "#EXTM3U" in r.text[:300] or ".m3u8" in url

        if is_m3u8:
            host = request.host_url.rstrip("/")
            if "onrender.com" in host and host.startswith("http://"):
                host = host.replace("http://", "https://")

            parsed = urllib.parse.urlparse(url)
            base_dir = url.rsplit("/", 1)[0] if "/" in url else url

            def resolver(rel):
                if rel.startswith(("http://", "https://")):
                    return rel
                if rel.startswith("//"):
                    return f"{parsed.scheme}:{rel}"
                if rel.startswith("/"):
                    return f"{parsed.scheme}://{parsed.netloc}{rel}"
                return f"{base_dir}/{rel}"

            def proxify(u):
                enc = urllib.parse.quote(u, safe='')
                ref = urllib.parse.quote(referer, safe='')
                return f"{host}/api/proxy?url={enc}&referer={ref}"

            linhas = []
            for linha in r.text.splitlines():
                linha_stripped = linha.strip()
                if not linha_stripped:
                    linhas.append(linha)
                    continue
                if 'URI="' in linha_stripped:
                    def repl_uri(m):
                        return f'URI="{proxify(resolver(m.group(1)))}"'
                    linhas.append(re.sub(r'URI="([^"]+)"', repl_uri, linha))
                    continue
                if linha_stripped.startswith("#"):
                    linhas.append(linha)
                    continue
                linhas.append(proxify(resolver(linha_stripped)))

            return Response(
                "\n".join(linhas),
                content_type="application/vnd.apple.mpegurl"
            )

        return Response(r.content, content_type=content_type)

    except Exception as e:
        return jsonify({"erro_proxy": str(e), "url_tentada": url}), 500

@app.route("/api/proxy/vip")
def proxy_vip():
    url = request.args.get("url")
    referer = request.args.get("referer", "https://embedplayer2.xyz/")
    if not url:
        return "Faltando parametro ?url=", 400

    try:
        extra_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": referer,
            "Origin": referer.rsplit("/", 1)[0] if referer else "https://embedplayer2.xyz",
            "Accept": "*/*",
            "Accept-Language": "pt-BR,pt;q=0.9",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "cross-site",
        }

        r = http_get(url, extra_headers, timeout=15)
        content_type = r.headers.get("Content-Type", "application/octet-stream")
        is_m3u8 = "#EXTM3U" in r.text[:300] or ".m3u8" in url

        if is_m3u8:
            host = request.host_url.rstrip("/")
            if "onrender.com" in host and host.startswith("http://"):
                host = host.replace("http://", "https://")

            parsed = urllib.parse.urlparse(url)
            base_dir = url.rsplit("/", 1)[0] if "/" in url else url

            def resolver(rel):
                if rel.startswith(("http://", "https://")):
                    return rel
                if rel.startswith("//"):
                    return f"{parsed.scheme}:{rel}"
                if rel.startswith("/"):
                    return f"{parsed.scheme}://{parsed.netloc}{rel}"
                return f"{base_dir}/{rel}"

            def proxify(u):
                enc = urllib.parse.quote(u, safe='')
                ref = urllib.parse.quote(referer, safe='')
                return f"{host}/api/proxy/vip?url={enc}&referer={ref}"

            linhas = []
            for linha in r.text.splitlines():
                linha_stripped = linha.strip()
                if not linha_stripped:
                    linhas.append(linha)
                    continue
                if 'URI="' in linha_stripped:
                    def repl_uri(m):
                        return f'URI="{proxify(resolver(m.group(1)))}"'
                    linhas.append(re.sub(r'URI="([^"]+)"', repl_uri, linha))
                    continue
                if linha_stripped.startswith("#"):
                    linhas.append(linha)
                    continue
                linhas.append(proxify(resolver(linha_stripped)))

            return Response(
                "\n".join(linhas),
                content_type="application/vnd.apple.mpegurl"
            )

        return Response(r.content, content_type=content_type)

    except Exception as e:
        return jsonify({"erro_proxy_vip": str(e), "url_tentada": url}), 500

@app.route("/api/teste-bloqueio")
def teste_bloqueio():
    try:
        headers_page = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Referer': 'https://v2.watchplay.shop/'
        }
        r_page = requests.get('https://v2.watchplay.shop/movie/550', headers=headers_page, timeout=10)
        m = re.search(r'url:\s*["\']([^"\']+)["\']', r_page.text)
        
        if not m:
            return jsonify({"erro": "Não achou o M3U8 no HTML"}), 500
            
        m3u8_url = m.group(1).replace('\\/', '/')
        
        headers_video = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Referer': 'https://v2.watchplay.shop/',
            'Origin': 'https://v2.watchplay.shop'
        }
        
        r_video = requests.get(m3u8_url, headers=headers_video, timeout=10)
        
        return jsonify({
            "link_extraido": m3u8_url,
            "status_do_video": r_video.status_code,
            "motivo": "Se status 403, o Vercel está bloqueado pelo Cloudflare. Se status 200, o link está acessível.",
            "preview_resposta": r_video.text[:200] if r_video.status_code != 200 else "OK"
        })
        
    except Exception as e:
        return jsonify({"erro": str(e)}), 500

@app.route("/api/debug/fetch")
def debug_fetch():
    url = request.args.get("url")
    if not url:
        return jsonify({"erro": "Faltando ?url="}), 400

    try:
        r = requests.get(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Referer": "https://playerflix.ink/",
        }, timeout=15)
        return Response(r.text, content_type="text/plain; charset=utf-8")
    except Exception as e:
        return jsonify({"erro": str(e)}), 500

@app.route("/api/debug/post", methods=["POST"])
def debug_post():
    url = request.args.get("url")
    referer = request.args.get("referer", "")
    if not url:
        return jsonify({"erro": "Faltando ?url="}), 400

    try:
        body = request.get_json(silent=True) or {}
        data_str = body.get("data", "")

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://embedplayer2.xyz",
        }
        if referer:
            headers["Referer"] = referer

        r = requests.post(url, headers=headers, data=data_str, timeout=15)
        return Response(r.text, content_type="text/plain; charset=utf-8")
    except Exception as e:
        return jsonify({"erro": str(e)}), 500

if __name__ == "__main__":
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)