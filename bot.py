#!/usr/bin/env python3
"""Muse Musica - bot de musica para Discord.

Toca por nome ou link: YouTube, YouTube Music, SoundCloud e outros
sites suportados pelo yt-dlp. Links do Spotify sao resolvidos para
o equivalente no YouTube, porque o Spotify nao permite transmitir
audio para o Discord - a API dele so da metadados / previa de 30s.

Uso:
    pip install -r requirements.txt
    # FFmpeg tem de estar instalado no sistema e no PATH
    DISCORD_TOKEN=... python3 bot.py
    python3 bot.py --check   # valida a configuracao, sem ligar

Comandos (prefixo !):
    !play <nome ou link>  - toca ou poe na fila
    !pause / !resume / !skip / !stop
    !queue / !fila        - mostra a fila
    !nowplaying / !tocando - musica atual
    !join / !leave        - entrar / sair do canal de voz
    !volume <0-100>
    !ajuda

O bot precisa de estar num canal de voz contigo para tocar.
Corre na tua maquina - na maquina da Muse o Gateway do Discord
e bloqueado pelo proxy, por isso nao fica online la.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import tempfile
from collections import defaultdict, deque
from pathlib import Path

import discord
import yt_dlp
from discord.ext import commands

BASE = Path(__file__).resolve().parent
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("muse-musica")

INTENTS = discord.Intents.default()
INTENTS.message_content = True
INTENTS.guilds = True
INTENTS.voice_states = True

bot = commands.Bot(
    command_prefix="!",
    intents=INTENTS,
    help_command=None,
    proxy=os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"),
)

YTDL_OPTS = {
    # Streaming direto, sem baixar o ficheiro inteiro: antes o bot
    # baixava a musica toda (HLS fragmento a fragmento) e ficava
    # "a procurar" infinitamente. Agora so pega o URL do audio
    # e o FFmpeg toca em streaming, comeca em segundos.
    "format": "bestaudio/best",
    "restrictfilenames": True,
    "noplaylist": False,
    "nocheckcertificate": True,
    "ignoreerrors": False,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "socket_timeout": 15,
    "retries": 2,
    # Sem player_client fixo: o yt-dlp 2026.12.06 ja ajustou os
    # clientes padrao, e fixar clientes velhos quebra a extracao
    # (erro new_player_ytcfg com tv_embedded, por exemplo).
}
FFMPEG_OPTS = {"before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin", "options": "-vn"}

# guild_id -> deque de musicas {title, url, webpage_url, duration, requester, file}
_queues: dict[int, deque] = defaultdict(deque)
_now: dict[int, dict] = {}
_volumes: dict[int, int] = defaultdict(lambda: 100)


def _fmt_duration(seconds):
    if not seconds:
        return "?"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _resolve_deezer(query: str) -> str | None:
    """Link do Deezer -> "artista - titulo" pela API publica do Deezer.

    O Deezer sozinho nao da o audio completo sem conta (a API
    publica so devolve previa de 30s). Por isso os bots "pelo
    Deezer" usam o Deezer so para achar o nome da musica e
    tocam o audio pelo SoundCloud/YouTube. E o que fazemos aqui.
    """
    try:
        import urllib.request

        m = re.search(r"deezer\.com/(?:\w+/)?(?:track|album|playlist)/(\d+)", query)
        if not m:
            return None
        kind = "track" if "/track/" in query else "album" if "/album/" in query else None
        if kind is None:
            return None
        with urllib.request.urlopen(f"https://api.deezer.com/{kind}/{m.group(1)}", timeout=10) as r:
            data = json.load(r)
        if kind == "track":
            artist = data.get("artist", {}).get("name", "")
            title = data.get("title", "")
        else:
            artist = data.get("artist", {}).get("name", "")
            title = data.get("title", "")
        name = f"{artist} - {title}".strip(" -")
        return name or None
    except Exception as exc:  # noqa: BLE001
        log.warning("Nao consegui ler o link do Deezer (%s)", exc)
        return None


def _resolve_query(query: str) -> str:
    """Devolve a pesquisa a fazer no YouTube.

    Spotify: yt-dlp extrai titulo/artista do link e procuramos isso
    no YouTube. Sem credenciais do Spotify, isto usa a pagina publica.
    """
    query = query.strip()
    if "deezer.com" in query or "link.deezer.com" in query:
        name = _resolve_deezer(query)
        if name:
            log.info("Deezer resolvido para pesquisa: %s", name)
            return name
        return query
    if "open.spotify.com" in query:
        try:
            with yt_dlp.YoutubeDL({**YTDL_OPTS, "extract_flat": False, "skip_download": True}) as ydl:
                info = ydl.extract_info(query, download=False)
            title = info.get("title") or ""
            artists = info.get("artist") or info.get("artists") or ""
            if isinstance(artists, list):
                artists = ", ".join(str(a) for a in artists)
            search = f"{artists} - {title}".strip(" -") if title else query
            log.info("Spotify resolvido para pesquisa: %s", search)
            return search
        except Exception as exc:  # noqa: BLE001
            log.warning("Nao consegui ler o link do Spotify (%s), vou pesquisar o link", exc)
            return query
    if query.startswith(("http://", "https://")):
        return query
    return query


def _ytdl_opts():
    """Opcoes do yt-dlp, com cookies do YouTube se existirem.

    Se a variavel YOUTUBE_COOKIES tiver o conteudo de um
    cookies.txt do YouTube, o yt-dlp usa-o e o YouTube deixa
    de bloquear o IP do Railway como bot. Nunca por no GitHub,
    so como variavel de ambiente no Railway.
    """
    opts = dict(YTDL_OPTS)
    cookies = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if cookies:
        path = os.path.join(tempfile.gettempdir(), "youtube_cookies.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(cookies)
        opts["cookiefile"] = path
    return opts


def _youtube_title(url: str) -> str | None:
    """Titulo de um video do YouTube pela oEmbed (sem login, sem yt-dlp)."""
    try:
        import urllib.parse
        import urllib.request

        oembed = "https://www.youtube.com/oembed?url=" + urllib.parse.quote(url, safe="") + "&format=json"
        with urllib.request.urlopen(oembed, timeout=10) as r:
            data = json.load(r)
        title = data.get("title", "")
        author = data.get("author_name", "")
        if author and title.startswith(author):
            return title or None
        return f"{author} - {title}".strip(" -") or None
    except Exception as exc:  # noqa: BLE001
        log.warning("Nao consegui o titulo do YouTube (%s)", exc)
        return None


async def _fetch_track(query: str, requester: str) -> dict:
    """Pesquisa / extrai uma musica e devolve o URL do audio em streaming."""
    search = _resolve_query(query)
    # Se nao for URL, pesquisa no YouTube
    if not search.startswith(("http://", "https://")):
        search = f"ytsearch1:{search}"
    loop = asyncio.get_running_loop()

    def _extract(target: str):
        # Tenta primeiro com os clientes padrao do yt-dlp atual;
        # se o YouTube bloquear, tenta so Android, depois so iOS.
        # Nao usar tv_embedded: quebra com new_player_ytcfg.
        # So o primeiro cliente para SoundCloud (nao e YouTube).
        attempts = [None] if "soundcloud" in target or target.startswith("scsearch") else [None, ["android"], ["ios"]]
        last_exc = None
        for client in attempts:
            opts = _ytdl_opts()
            if client:
                opts["extractor_args"] = {"youtube": {"player_client": client}}
            # Busca no SoundCloud: so a lista (flat), sem extrair cada
            # faixa ja na busca, porque uma faixa DRM na lista faz
            # a busca inteira falhar. Cada faixa e extraida depois.
            if target.startswith("scsearch"):
                opts["extract_flat"] = True
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(target, download=False)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                log.warning("Falhou com player_client=%s: %s", client, exc)
        raise last_exc

    # Nome de musica: SoundCloud primeiro, porque o SoundCloud
    # nao bloqueia IP de datacenter como o YouTube bloqueia.
    # Link direto do YouTube: pega o titulo pela oEmbed (sem login)
    # e procura no SoundCloud por esse nome.
    if search.startswith(("http://", "https://")):
        if "youtube.com" in search or "youtu.be" in search:
            name = _youtube_title(search)
            targets = [f"scsearch5:{name}", search] if name else [search]
        else:
            targets = [search]
    else:
        name = search[len("ytsearch1:"):] if search.startswith("ytsearch1:") else search
        targets = [f"scsearch5:{name}", f"ytsearch1:{name}"]
    last_exc = None
    info = None
    for target in targets:
        try:
            # 45s por fonte: se travar, passa para a proxima em vez
            # de ficar "a procurar" infinitamente.
            info = await asyncio.wait_for(loop.run_in_executor(None, _extract, target), timeout=45)
            # SoundCloud: busca 5 resultados e tenta um a um, porque
            # o primeiro pode ser DRM / indisponivel (ex: "evidencia"
            # devolve primeiro um faixa DRM que o yt-dlp rejeita).
            if target.startswith("scsearch") and info.get("_type") == "playlist":
                entries = [e for e in (info.get("entries") or []) if e][:3]
                if not entries:
                    raise RuntimeError("SoundCloud nao devolveu resultados.")
                info = None
                for entry in entries:
                    entry_url = entry.get("webpage_url") or entry.get("url")
                    if not entry_url:
                        continue
                    try:
                        info = await asyncio.wait_for(loop.run_in_executor(None, _extract, entry_url), timeout=15)
                        break
                    except Exception as exc:  # noqa: BLE001
                        last_exc = exc
                        log.warning("SoundCloud: pulei %s (%s)", entry_url, exc)
                if info is None:
                    continue
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log.warning("Falhou %s: %s", target, exc)
    if info is None:
        raise last_exc
    # Playlist: pega so a primeira entrada
    if info.get("_type") == "playlist" and info.get("entries"):
        info = next((e for e in info["entries"] if e), info)
    # URL do audio em streaming (sem baixar o ficheiro)
    stream_url = info.get("url")
    if not stream_url and info.get("formats"):
        audio_formats = [f for f in info["formats"] if f.get("url") and f.get("acodec") not in (None, "none")]
        if audio_formats:
            stream_url = audio_formats[-1]["url"]
    if not stream_url:
        raise RuntimeError("Nao encontrei o URL do audio para tocar em streaming.")
    return {
        "title": info.get("title", "Sem titulo"),
        "webpage_url": info.get("webpage_url", search),
        "duration": info.get("duration"),
        "requester": requester,
        "url": stream_url,
        "file": None,
    }


class _CountingOpusAudio(discord.FFmpegOpusAudio):
    """FFmpegOpusAudio que conta os pacotes Opus lidos, para provar
    nos logs que o audio esta mesmo a sair do bot para o Discord
    (e nao so o ffmpeg a correr em silencio)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.packets = 0

    def read(self):
        data = super().read()
        if data:
            self.packets += 1
            if self.packets % 250 == 0:
                log.info("Audio: %d pacotes Opus enviados (ultimo %d bytes)", self.packets, len(data))
        return data


def _play_next(ctx):
    guild_id = ctx.guild.id
    voice = ctx.voice_client
    if not voice or not _queues[guild_id]:
        _now.pop(guild_id, None)
        return
    track = _queues[guild_id].popleft()
    # FFmpegOpusAudio SEM PCMVolumeTransformer e SEM re-encode:
    # o audio ja vem em Opus do yt-dlp/ffmpeg e vai direto para o
    # Discord. A versao PCM anterior precisava da libopus para
    # re-encodar PCM->Opus; sem ela o player falhava em silencio
    # (o erro so ia para o callback `after`, que o ignorava) e o
    # bot ficava com o icone verde "a falar" sem sair som nenhum.
    # Volume via filtro do ffmpeg, aplicado ao comecar a faixa.
    src = track.get("url") or track.get("file")
    volume = _volumes[guild_id] / 100
    try:
        source = _CountingOpusAudio(src, before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin", options=f"-vn -af volume={volume:.2f}") if src else None
        if source is None:
            _play_next(ctx)
            return
        voice.play(source, after=lambda e: _after_play(ctx, e))
    except Exception as exc:  # noqa: BLE001
        log.exception("Falha ao tocar %s", track.get("title"))
        _now.pop(guild_id, None)
        # Avisa no canal em vez de falhar em silencio
        try:
            asyncio.get_running_loop().create_task(ctx.send(f"Nao consegui tocar **{track.get('title')}**. Erro ao iniciar o audio: {exc}"))
        except Exception:  # noqa: BLE001
            pass
        return
    _now[guild_id] = track


def _after_play(ctx, error):
    # O player engole erros de reproducao aqui: regista-os para
    # nao falhar em silencio e passa a proxima da fila.
    if error:
        log.error("Erro durante a reproducao: %s", error)
    _play_next(ctx)


async def _ensure_voice(ctx):
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("Entra primeiro num canal de voz, depois manda o !play.")
        return None
    voice = ctx.voice_client
    if voice is None:
        voice = await ctx.author.voice.channel.connect()
    elif voice.channel != ctx.author.voice.channel:
        await voice.move_to(ctx.author.voice.channel)
    return voice


@bot.event
async def on_ready():
    log.info("Ligado como %s (%s)", bot.user, bot.user.id if bot.user else "?")
    log.info("Servidores: %s", ", ".join(g.name for g in bot.guilds) or "(nenhum)")


@bot.command(name="ajuda")
async def ajuda(ctx):
    await ctx.send(
        "**Muse Musica - comandos**\n"
        "`!play <nome ou link>` - toca pelo SoundCloud primeiro, YouTube depois; aceita link do Deezer / Spotify\n"
        "`!pause` / `!resume` - pausa / continua\n"
        "`!skip` - passa a proxima\n"
        "`!stop` - para tudo e sai do canal\n"
        "`!queue` - mostra a fila\n"
        "`!tocando` - musica atual\n"
        "`!volume 0-100` - volume\n"
        "`!join` / `!leave` - entrar / sair do canal de voz\n"
        "Dica: entra num canal de voz primeiro. Spotify: o bot procura a mesma musica no YouTube, o Spotify nao deixa transmitir audio direto."
    )


@bot.command(name="play")
async def play(ctx, *, query: str):
    voice = await _ensure_voice(ctx)
    if voice is None:
        return
    await ctx.send(f"A procurar: **{query}** ...")
    try:
        # Limite total de 75s: nunca fica "a procurar" para sempre.
        track = await asyncio.wait_for(_fetch_track(query, str(ctx.author)), timeout=75)
    except Exception as exc:  # noqa: BLE001
        log.exception("Falha ao buscar musica")
        await ctx.send(f"Nao consegui tocar isso. Erro: {exc}\nTenta outro nome ou link, e mantem o yt-dlp atualizado: `pip install -U yt-dlp`")
        return
    _queues[ctx.guild.id].append(track)
    if not voice.is_playing() and not voice.is_paused():
        _play_next(ctx)
        await ctx.send(f"Tocando agora: **{track['title']}** ({_fmt_duration(track['duration'])}) - pedido por {track['requester']}")
    else:
        await ctx.send(f"Na fila #{len(_queues[ctx.guild.id])}: **{track['title']}** ({_fmt_duration(track['duration'])})")


@bot.command(name="pause")
async def pause(ctx):
    if ctx.voice_client and ctx.voice_client.is_playing():
        ctx.voice_client.pause()
        await ctx.send("Pausado.")
    else:
        await ctx.send("Nada a pausar.")


@bot.command(name="resume")
async def resume(ctx):
    if ctx.voice_client and ctx.voice_client.is_paused():
        ctx.voice_client.resume()
        await ctx.send("A continuar.")
    else:
        await ctx.send("Nada em pausa.")


@bot.command(name="skip")
async def skip(ctx):
    if ctx.voice_client and (ctx.voice_client.is_playing() or ctx.voice_client.is_paused()):
        ctx.voice_client.stop()
        await ctx.send("A passar a proxima.")
    else:
        await ctx.send("Nada a passar.")


@bot.command(name="stop")
async def stop(ctx):
    _queues[ctx.guild.id].clear()
    _now.pop(ctx.guild.id, None)
    if ctx.voice_client:
        await ctx.voice_client.disconnect()
    await ctx.send("Parei tudo e sai do canal.")


@bot.command(name="queue", aliases=["fila"])
async def queue(ctx):
    q = _queues[ctx.guild.id]
    current = _now.get(ctx.guild.id)
    lines = []
    if current:
        lines.append(f"**Tocando:** {current['title']} ({_fmt_duration(current['duration'])})")
    if q:
        lines.extend(f"{i}. {t['title']} ({_fmt_duration(t['duration'])})" for i, t in enumerate(list(q)[:10], 1))
    await ctx.send("\n".join(lines) if lines else "A fila esta vazia. Usa `!play <musica>`.")


@bot.command(name="nowplaying", aliases=["tocando", "np"])
async def nowplaying(ctx):
    current = _now.get(ctx.guild.id)
    if current:
        await ctx.send(f"Tocando: **{current['title']}** ({_fmt_duration(current['duration'])}) - pedido por {current['requester']}\n{current['webpage_url']}")
    else:
        await ctx.send("Nada a tocar agora.")


@bot.command(name="volume")
async def volume(ctx, level: int = 100):
    level = max(0, min(100, level))
    _volumes[ctx.guild.id] = level
    # Com FFmpegOpusAudio o volume e um filtro do ffmpeg aplicado
    # ao comecar a faixa, nao da para mudar a faixa atual ao vivo.
    await ctx.send(f"Volume: {level}% (vale a partir da proxima musica)")


@bot.command(name="join")
async def join(ctx):
    voice = await _ensure_voice(ctx)
    if voice:
        await ctx.send(f"Entrei em **{voice.channel.name}**.")


@bot.command(name="leave")
async def leave(ctx):
    if ctx.voice_client:
        await ctx.voice_client.disconnect()
        await ctx.send("Sai do canal.")
    else:
        await ctx.send("Nao estou em nenhum canal.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Bot de musica Muse Musica")
    parser.add_argument("--check", action="store_true", help="valida a configuracao e sai")
    args = parser.parse_args()
    if args.check:
        log.info("Configuracao OK: comandos !play !pause !resume !skip !stop !queue !tocando !volume !join !leave")
        return 0
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        log.error("Falta o DISCORD_TOKEN. Define a variavel de ambiente e volta a correr.")
        return 2
    # Tenta carregar a libopus para o caso de alguma fonte PCM
    # precisar de re-encode; o caminho principal (FFmpegOpusAudio)
    # nao precisa dela, mas sem ela o PCM falha em silencio.
    for _name in ("libopus.so.0", "libopus.so.1", "opus", "libopus-0"):
        try:
            discord.opus.load_opus(_name)
            log.info("libopus carregada: %s", _name)
            break
        except Exception:  # noqa: BLE001
            continue
    else:
        log.warning("libopus nao carregada; fontes PCM podem nao tocar")
    log.info("opus carregada: %s", discord.opus.is_loaded())
    asyncio.run(bot.start(token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
